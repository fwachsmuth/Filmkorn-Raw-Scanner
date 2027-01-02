#!/usr/bin/python3
"""Raspi-side Scan Control Glue communicating between Raspi, Arduino and the Raspi HQ Cam"""

from dataclasses import dataclass
from time import sleep
from typing import Optional
import argparse
import enum
import errno
import fcntl
import io
import math
import subprocess
import sys
import signal
import socket
import time
import os
import os.path
from pathlib import Path
import secrets
import select
import struct
import atexit
import threading
from collections import deque
import json
import re
import logging

from datetime import datetime
from raw_histogram import (CAMERA_BUFFERS, FULL_RESOLUTION, HALF_RESOLUTION, ExposureCalibration,
                           RawPreview, gate_clipped, settled_exposure)
from usb_resources import sync_host_resources, sync_usb_resources
import controller_protocol as protocol
from controller_protocol import Command, Page, PanelStatus, TransportStatus
import ethernet_recovery
import monitor
import temporary_ssh
from remote_panel import RemotePanel, wifi_setup_overlay
import scanner_identity
import scanner_releases as releases
import system_update
import update_notice
import update_progress
import console_display
from update_dialog import UpdateDialog
import scanner_overlays as overlays
import scan_transfer
from scan_roll import EMPTY_GATE_FRAMES, DiskWait, Roll
from transfer_queue import DrainStatus, TransferQueue, has_pending_files
from roll_receiver import usb_volume
import storage_guard
from pairing import manage
from settings_backup import (AWB_FILE, BOARD_REV_FILE, FILMEND_FILE, LOCALE_FILE, MOTOR_CALIB_FILE,
                             PAIRING_FILES, TARGET_FILE, WIFI_NETWORKS_FILE, SettingsBackup, valid_motor_calib)
import dng_packing
import scan_dng
from scan_dng import SENSOR_BIT_DEPTH

display = monitor.Monitor()

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# basic configuration variables
RAW_DIRS_PATH = "/mnt/ramdisk/" # This is where the camera saves to. Has to end with a slash

# Allow the film to settle before the first row starts exposing.
FILM_SETTLE_NS = 20_000_000

# --- Controller MCU (ATmega328P) Power Switch ---
UC_POWER_GPIO = 16  # GPIO16 (physical pin 36) enables µC power switch on the controller PCB
UC_POWER_BOOT_DELAY_S = 0.5  # allow the ATmega328P to boot before first I2C transaction
UC_STATUS_TIMEOUT_S = 2.0  # Allow for the bootloader after cycling controller power.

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
USB_NOTICE_SECONDS = 15
USB3_CHECK_INTERVAL_S = 5.0
USB_CHECKING = Path("/run/filmkorn-usb.checking")
USB_FAILED = Path("/run/filmkorn-usb.failed")
SHUTTER_SPEED_RANGE = 300, 500_000  # 300µs to 0.5s. This defines the range of the exposure potentiometer
EXPOSURE_VAL_FACTOR = math.log(SHUTTER_SPEED_RANGE[1] / SHUTTER_SPEED_RANGE[0]) / 1024
EXPOSURE_LOCK_FILE = os.path.join(os.path.dirname(__file__), ".exposure_lock")

storage_location = None
_target_lock = threading.RLock()
current_screen = None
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
current_resolution_switch = None
last_resolution_label = None
last_sleep_toggle = 0.0
sleep_mode = False
last_sleep_button_state = 1
last_sleep_button_change = 0.0
sleep_button_armed = True
idle_since = None
SLEEP_TIMEOUT_S = 15 * 60
SCAN_IDLE_TIMEOUT = 3.0  # seconds of continuous IDLE during scan before re-sending READY
shutter_speed = None
preview_zoom = 0  # Lamp off
raw_preview = None
overlay_supported = True
overlay_retry_count = 0
usb_speed_warning_logged = False
usb_power_warning_logged = False
last_usb_power_check = 0.0
last_usb_speed_check = 0.0
power_warning_active = False
usb3_warning_active = False
dmesg_since = None

update_mode = False
update_dialog = UpdateDialog()
update_in_progress = False
update_process = None
pairing_mode = False
pairing_session = None
pairing_deadline = None
pairing_display = None
pairing_requests = None
pairing_automatic = False
logs_mode = False
logs_in_progress = False
unpair_in_progress = False
unpair_mode = False
unpair_confirmation_selected = 0  # 0 = No, 1 = Yes
AWB_ON, AWB_OFF = 0, 1
awb_stored_idx = AWB_ON
AWB_OPTIONS = ("awb.on", "awb.off")
menu_mode = False
menu_selected = 0
remote_panel = None
# Scan target selection
target_mode = False
target_selected = 0
target_stored_idx = 2  # Default to GPIO5 (auto mode)
target_validation_error = None
last_target_unknown_command = None  # Track last unknown command to avoid log spam
TARGET_COMMANDS = (Command.TARGET_PREV, Command.TARGET_NEXT, Command.TARGET_CONFIRM, Command.TARGET_CANCEL)
TARGET_OPTIONS = [
    ("USB-Drive", 1),      # storage_location = 1
    ("Host Computer", 0),  # storage_location = 0
    ("GPIO5", 2),          # storage_location = read from GPIO5
]
# WiFi setup mode
wifi_mode = False
wifi_selected = 0
wifi_portal_process = None
wifi_pending_setup = None
wifi_result_until = None
wifi_result_success = False
LEGACY_MENU_ITEMS = [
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
# Row order is part of the controller protocol. Each group has its own page
# so that queued arrows and confirmations cannot cross a page change.
MENU_GROUPS = {
    Page.MAIN: ("menu.item.scan-target", "menu.item.preview-wb", "menu.item.language",
                "menu.item.transport", "menu.item.maintenance", "menu.item.connections", "menu.item.remote"),
    Page.TRANSPORT: ("menu.item.filmend-sensor", "menu.item.calibrate-motor"),
    Page.MAINTENANCE: ("menu.item.firmware-update", "menu.item.create-debug-log", "menu.item.factory-reset"),
    Page.CONNECTIONS: ("menu.item.start-pairing", "menu.item.setup-wifi", "menu.item.ssh"),
    Page.CALIBRATE: ("btn.cancel", "motor.start"),
}
GROUP_PAGES = {
    Page.MAIN: "menu", Page.TRANSPORT: "transport", Page.MAINTENANCE: "maintenance",
    Page.CONNECTIONS: "connections", Page.CALIBRATE: "calibrate",
}
LOCAL_ACTIONS = {
    "menu.item.calibrate-motor", "menu.item.start-pairing", "menu.item.firmware-update",
    "menu.item.factory-reset", "menu.item.setup-wifi", "menu.item.remote", "menu.item.ssh",
}
MENU_ITEMS = MENU_GROUPS[Page.MAIN]

# --- Localization ---
LOCALE_OPTIONS = [
    ("en", "English"),
    ("de", "Deutsch"),
    ("es", "Español"),
    ("it", "Italiano"),
    ("fr", "Français"),
]
LOCALES_DIR = os.path.join(os.path.dirname(__file__), "locales")
MOTOR_CALIB_DEFAULT = 100  # default motorMinDuty when no calibration is stored
# The Pi stores the menu index. The controller only needs the sensor mode.
filmend_stored_idx = 0  # Default to Normal
FILMEND_CONTENTS_IDX = 3
SENSOR_DISABLED = 2
FILMEND_OPTIONS = [
    ("filmend.option.normal",   0),  # HIGH=film present, LOW=no film (default)
    ("filmend.option.inverted", 1),  # LOW=film present, HIGH=no film
    ("filmend.option.none",     SENSOR_DISABLED),
    ("filmend.option.contents", SENSOR_DISABLED),
]
FILMEND_DEFAULT_IDX = 0
current_locale = "en"
_translations: dict = {}

current_version_label = None
NOTICE_SCREENS = {"insert-film", "ready-to-scan", "ready-to-scan-local", "ready-to-scan-net"}
IDLE_SCREENS = NOTICE_SCREENS | {"no-usb3-drive", "no-drive-connected"}
USB_NOTICE_SCREENS = {"no-drive-connected", "insert-film", "ready-to-scan-local", "no-usb3-drive"}
mcu_flash_in_progress = False
MCU_FLASH_SCRIPT = os.path.join(repo_root, "scan-controller", "bootstrap", "flash-atmega328.sh")
MCU_HEX_HASH_FILE = os.path.join(os.path.dirname(__file__), ".mcu_hex_hash")

arduino_i2c_address = 42
settings_backup = SettingsBackup(arduino_i2c_address)

# Pairing scripts and the WiFi portal can change these files outside the scanner.
EEPROM_WATCH_FILES = [*PAIRING_FILES, WIFI_NETWORKS_FILE]
EEPROM_PAIRING_MTIME_INTERVAL = 3.0  # seconds between mtime checks
_eeprom_pairing_mtimes: "dict[str, float]" = {}
_eeprom_last_mtime_check: float = 0.0

STATUS_SCREENS = {
    *overlays.PAIRING_MIGRATION_SCREENS,
    "insert-film",
    "ready-to-scan",
    "ready-to-scan-local",
    "ready-to-scan-net",
    "no-drive-connected",
    "waiting-for-files-to-sync",
    *overlays.MAC_ERRORS,
    "no-host-computer-paired-yet",
    "updating-ino",
    "calibrating-motor",
    "motor-calibration-failed",
}
# Screens that must not be replaced by film-sensor state changes (insert-film / ready-to-scan).
# These represent conditions that must be resolved before scanning can proceed.
SCAN_BLOCKING_SCREENS = {
    *overlays.PAIRING_MIGRATION_SCREENS,
    "checking-filesystem",
    "checking-host",
    *overlays.MAC_ERRORS,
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

PID_FILE_PATH = "/tmp/scanner.pid"
_instance = None


def _claim_instance():
    global _instance
    # Keep one inode locked through camera close and power-down. The kernel
    # releases it at exit even after a crash. A stale PID has no authority.
    fd = os.open(PID_FILE_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit("Another scanner process is running.")
    _instance = os.fdopen(fd, "r+")
    _instance.truncate(0)
    _instance.write(str(os.getpid()))
    _instance.flush()


def _minimum_exposure():
    limits = camera.camera_controls.get("ExposureTime")
    return limits[0] if limits else None


def _exposure_meter():
    return ExposureCalibration(SHUTTER_SPEED_RANGE, _raw_size(), _minimum_exposure())


class FlatCapture:
    """One trial. Only the controller loop can change camera controls."""

    def __init__(self, shutter=10_000, meter=None):
        self.meter = meter or _exposure_meter()
        self.preview = RawPreview(self.meter.trial_shutter(shutter))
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
                self.dng = scan_dng.encode(request, _raw_size())
        except Exception:
            logging.exception("Could not capture the empty gate")
            self.failed = True


class State:
    def __init__(self):
        self.roll = Roll(FPS_AVG_WINDOW)
        self.scanning = False
        self.transfer = TransferQueue()
        self.needs_setup = False
        self.startup_confirmed = False
        self.system_check = False
        self.notices = update_notice.UpdateNotices()
        self.notice_text = ""
        self.notice_retry = 0
        self.usb_power_limited = scanner_identity.usb_power_limited()
        self.usb_notice_until = None
        self.wake_deadline = None
        self.standby_deadline = None
        self.preview_idle_since = None
        self.panel = None
        self.displayed_panel = None
        self.menu_group = Page.MAIN
        self.ssh = None
        self.setup_request = None
        self.overlay_retry = None
        self.wide_output = None
        self.preview_panel = None
        self.preview_fallback = None
        self.manual_pot = None
        self.requested_target = None
        self.pairing_drive = None
        self.target_failed = False
        self.host_error_screen = None
        self.target_probe = None
        self.retry_target_at = 0
        self.recheck_mac_at = 0
        self.preferences_loaded = False
        self.remote_step_until = 0
        self.late_request = None
        self.calibration = None
        self.locked_pot = None
        self.pot_movement = 0
        self.exposure_notice_until = 0
        # Only the film sensor can confirm an empty gate. A missing drive
        # also clears ready_to_scan, even with film in the scanner.
        self.reset_gate()

    def reset_gate(self):
        self.gate_empty = False
        self.flat_failed = False
        self.flat_capture = None
        self.flat_dng = None

    def set_raws_path(self):
        queue = Path(RAW_DIRS_PATH)
        self.roll.path_pattern = None
        try:
            target = scan_transfer.Destination(storage_location == 1)
            name = datetime.now().strftime("%Y-%m-%d at %H_%M_%S") + _resolution_suffix()
            folder = target.reserve(queue, name)
            remove_empty_dirs(keep=folder)
        except (OSError, ValueError, scan_transfer.Conflict) as exc:
            logging.error("Cannot open the scan folder: %s", exc)
            self.stop_scan()
            if isinstance(exc, scan_transfer.Conflict):
                show_screen("roll-conflict")
            elif storage_location == 0 and not self.transfer.draining:
                _await_target(0)
            else:
                show_screen("storage-error")
            return
        self.roll.path_pattern = os.path.join(folder, "{:08d}.dng")
        logging.info("Set raws path to %s", self.roll.path_pattern)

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
            if status.token == self.roll.token and sequence == self.roll.sequence:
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
        if (shutting_down or power_warning_active or update_dialog.deadline or update_in_progress
                or not _target_lock.acquire(blocking=False)):
            _end_transport(Command.SCAN_REJECTED, status.token)
            return
        self.roll.token = status.token
        try:
            self._start_checked(status)
        except Exception:
            logging.exception("Could not start capture")
            if self.scanning:
                self.stop_scan()
            else:
                _end_transport(Command.SCAN_REJECTED, status.token)
                self.transfer.release_scan_lock()
            show_screen("dng-error")
        finally:
            _target_lock.release()

    def _prepare_roll_camera(self):
        # START can precede the idle GPIO poll. Check before using a flat.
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
            scan_dng.check_raw_config(camera.camera_configuration(), _raw_size())
        except Exception:
            logging.exception("Cannot verify the camera mode")
            show_screen("dng-error")
            return False
        self.roll.exposure = None
        return True

    def _start_checked(self, status):
        sequence = status.sequence
        if not status.armed or not status.lit or status.fault or status.pot > 1023:
            _end_transport(Command.SCAN_REJECTED, status.token)
            show_screen("transport-error")
            return
        if not self._prepare_roll_camera():
            _end_transport(Command.SCAN_REJECTED, self.roll.token)
            return
        if self.locked_pot is None:
            _exposure_sample([status.pot & 255, status.pot >> 8, 1], idle=True)
        if shutter_speed is None:
            logging.warning("Waiting for the exposure setting before scanning")
            _end_transport(Command.SCAN_REJECTED, self.roll.token)
            tell_arduino(Command.TELL_INITVALUES)
            return
        if not self._claim_storage(Command.SCAN_REJECTED):
            return
        self.gate_empty = False
        self.flat_capture = None
        self.target_probe = None  # Discard any idle check that predates this roll.
        self.scanning = True
        self.roll.begin(sequence)
        self.pot_movement = 0
        global last_fps_label, sleep_mode
        last_fps_label = None
        sleep_mode = False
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
        roll = self.roll
        if _roll_conflict():
            _end_transport(reject, roll.token)
            show_screen("roll-conflict")
            return False
        if self.transfer.busy(RAW_DIRS_PATH):
            _end_transport(reject, roll.token)
            show_screen("waiting-for-files-to-sync")
            return False
        if storage_location != _selected_route():
            logging.warning("The scan target changed. Wait for the new target.")
            _end_transport(reject, roll.token)
            return False
        if self.target_failed:
            _end_transport(reject, roll.token)
            show_screen("storage-error")
            return False
        if storage_location == 1 and not _usb_checked():
            show_screen("no-drive-connected")
            logging.warning("start_scan: blocked - no USB drive connected")
            _end_transport(reject, roll.token)
            return False
        if storage_location == 0 and not _is_paired():
            logging.warning("start_scan: blocked - no host computer paired")
            _end_transport(reject, roll.token)
            return False

        if storage_location == 0 and (not _is_ethernet_up() or not ethernet_sync_ready):
            logging.warning("start_scan: Ethernet sync is unavailable")
            _end_transport(reject, roll.token)
            _show_ethernet_warning()
            return False

        if not self.transfer.begin_scan():
            _end_transport(reject, roll.token)
            return False
        return True

    def stop_scan(self, arg_bytes=None):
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
            fault = status.fault or (self.scanning and status.token != self.roll.token)
            fault = not _end_transport(Command.ACK_STOP, status.token) or fault
            if not self.scanning:
                if fault:
                    show_screen("transport-error")
                return
        elif self.scanning:
            fault = not _end_transport(Command.ABORT_SCAN, self.roll.token)
        self.roll.token = None
        self.roll.disk_wait = None
        self.roll.last_progress = None
        self.reset_gate()
        with _target_lock:
            self.transfer.check_after_stop(RAW_DIRS_PATH, self.roll.path_pattern)
            self.scanning = False
            if not self.transfer.draining:
                self.transfer.release_scan_lock()
        self.roll.sequence = None
        self.roll.stop_requested = False
        self.roll.idle_since = None
        logging.info("Scanning stopped")
        try:
            set_lamp_off()
        except Exception:
            logging.exception("Failed to restore preview after STOP")
        if fault:
            show_screen("transport-error")
            return
        if self.transfer.draining:
            show_screen("waiting-for-files-to-sync")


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


def _save_preference(path, value):
    try:
        manage._write(Path(path), str(value).encode("utf-8"))
    except OSError:
        logging.exception("Could not save %s", path)
        show_update_screen([_("settings.write-error")])
        return False
    _eeprom_backup_all()
    return True


def _save_locale_setting(code):
    return _save_preference(LOCALE_FILE, code)


def _load_motor_calib() -> int:
    """Return the persisted motorMinDuty value, falling back to MOTOR_CALIB_DEFAULT."""
    if os.path.exists(MOTOR_CALIB_FILE):
        try:
            with open(MOTOR_CALIB_FILE, "rb") as f:
                data = f.read()
                if valid_motor_calib(data):
                    return int(data)
        except (IOError, ValueError):
            pass
    return MOTOR_CALIB_DEFAULT


def _motor_calib_result(reply):
    value = protocol.decode_motor_calibration(reply)
    if value is None:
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
    if _save_preference(MOTOR_CALIB_FILE, value):
        show_ready_to_scan()
    else:
        state.needs_setup = True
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
    return _save_preference(FILMEND_FILE, idx)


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
    return _save_preference(BOARD_REV_FILE, letter.upper())


def _get_target_switch_label() -> str:
    """Return the display label for the auto-detect target option.
    Rev D boards expose this via GPIO5; Rev E+ boards have a dedicated 'Target' switch."""
    rev = _load_board_rev()
    if rev is not None and rev >= "E":
        return _("target.switch")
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


def _render_page(render, *args, cache_key=None, local_only=False, **kwargs):
    """Render the shared wide page and a fallback for small HDMI displays."""
    def draw(size):
        if cache_key is None:
            return render(*args, size=size, **kwargs)
        key = (cache_key, size) if size == overlays.PANEL_SIZE else cache_key
        if key not in overlay_cache:
            overlay_cache[key] = render(*args, size=size, **kwargs)
        return overlay_cache[key]

    if preview_size is None:
        return None
    overlay = draw(preview_size)
    panel = overlays.Panel(draw(overlays.PANEL_SIZE)) if state.wide_output or not local_only else None
    return overlay, panel


def show_screen(message):
    global current_screen, pending_overlay, last_status_screen, idle_since
    if no_camera:
        return
    if update_mode or pairing_mode or menu_mode:
        return
    if message in ("no-drive-connected", "checking-filesystem", "usb-check-failed") or storage_location != 1:
        _clear_usb_speed_warning()
    if power_warning_active and not sleep_mode:
        message = "too-much-power"
    elif usb3_warning_active and message in ("insert-film", "ready-to-scan-local"):
        message = "no-usb3-drive"

    if message == "no-drive-connected":
        message = _usb_wait_screen()
    if state.transfer.draining and message in {"insert-film", "ready-to-scan", "ready-to-scan-local",
                                               "ready-to-scan-net", "no-drive-connected", "checking-filesystem"}:
        last_status_screen = message
        message = "waiting-for-files-to-sync"
    if current_screen != message:
        state.notice_text = ""
    current_screen = message
    if message in IDLE_SCREENS:
        idle_since = time.monotonic()
    else:
        idle_since = None
    if message in STATUS_SCREENS and message != "waiting-for-files-to-sync":
        last_status_screen = message
    # Keep the plain page for "Writing files". Present all other pages with their badges in one pass.
    hint = _("settings.hold") if message in ("insert-film", "ready-to-scan", "ready-to-scan-local",
                                            "ready-to-scan-net", "no-usb3-drive") else ""
    translate = _target_text if message in overlays.MAC_ERRORS else _
    pending_overlay = _render_page(overlays.status, message, translate, name=display.name, hint=hint, cache_key=message)
    _render_scan_overlay()
    _apply_overlay_if_ready()


def show_update_screen(lines, footer_left=None, footer_right=None, button_labels=None):
    global current_screen, pending_overlay, idle_since, overlay_ready
    overlay_key = "update:" + "|".join(lines) + f"|{footer_left}|{footer_right}|{button_labels}"
    current_screen = "update"
    idle_since = None
    if not preview_started:
        logging.info("Update screen: starting preview for overlay")
        try:
            camera_start()
        except Exception as exc:
            logging.error("Update screen: failed to start preview: %s", exc)
    pending_overlay = _render_page(overlays.update, lines, footer_left=footer_left, footer_right=footer_right,
                                   button_labels=button_labels, cache_key=None if pairing_mode or wifi_mode else overlay_key)
    overlay_ready = True
    _apply_overlay_if_ready()


def _menu_buttons():
    return {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}


def _transport_stopped() -> Optional[bool]:
    try:
        data = arduino.read_i2c_block_data(arduino_i2c_address, Command.STEP_TIMING.value,
                                           protocol.STEP_TIMING_SIZE)
        return protocol.transport_stopped(data)
    except OSError:
        return None


def _poll_update_notice():
    if (not state.startup_confirmed or state.needs_setup or state.scanning or state.transfer.draining
            or state.transfer.pending_count or state.target_probe or preview_zoom or _menu_active()
            or current_screen not in NOTICE_SCREENS or no_camera or sleep_mode or shutting_down
            or update_in_progress or power_warning_active or usb3_warning_active):
        return
    notices = state.notices
    now = time.time()
    due = notices.due(now)
    if not due and (state.notice_text or not notices.unread):
        return
    # A lamp-off rewind can leave the ready screen up. Only query the motor
    # when a check or a change to the idle display is pending.
    if time.monotonic() < state.notice_retry:
        return
    if not _transport_stopped():
        state.notice_retry = time.monotonic() + 1
        return
    if due:
        notices.poll(repo_root, now)
    text = _("update.notice", tag=notices.current.tag) if notices.unread else ""
    if text != state.notice_text:
        state.notice_text = text
        # Redraw the existing page without restarting its sleep timer.
        _render_scan_overlay()


def _release_highlights(notice, row):
    items = notice.notes
    if items:
        return overlays.Highlights(row, _("update.whats-new", tag=notice.tag), items)


def _show_update_selection():
    if update_dialog.preview is not None:
        show_update_screen([_("update.checking")])
        return
    if update_dialog.confirmation is not None and update_dialog.choice:
        choice = update_dialog.choice
        note = f"{choice.tag}  ·  {choice.revision[:12]}"
        if update_dialog.download:
            note += f"  ·  {(update_dialog.download + 999) // 1000} kB"
        _show_settings_page("update_confirm", [_("update.no"), _("update.yes")], update_dialog.confirmation,
                            title=_("update.confirm-title"), note=note)
        return
    if update_dialog.error:
        logging.error("update: error=%s", update_dialog.error)
        show_update_screen([_("update.error"), update_dialog.error, _("update.check-connection")])
        return
    if not update_dialog.tags:
        logging.info("update: no installable tags")
        status = "update.checking" if update_dialog.mailbox is not None else "update.no-update"
        if update_dialog.current_tag:
            show_update_screen([_(status), _("update.current", tag=update_dialog.current_tag)])
        else:
            show_update_screen([_("update.error"), _("update.unknown")])
        return

    note = _("update.current", tag=update_dialog.current_tag) if update_dialog.current_tag else ""
    notice = state.notices.current
    highlights = None
    if notice and notice.release in update_dialog.tags:
        highlights = _release_highlights(notice, update_dialog.tags.index(notice.release))
    _show_settings_page("update", [r.tag for r in update_dialog.tags], update_dialog.selected,
                        note=note, highlights=highlights)


def _enter_update_mode():
    global update_mode, update_dialog
    if update_in_progress or update_dialog.deadline or sleep_mode or shutting_down:
        return
    update_mode = True
    notice = state.notices.current
    update_dialog = UpdateDialog(preferred=notice.release if notice else None)
    state.notices.mark_seen()
    state.notice_text = ""
    try:
        update_dialog.set_tags(releases.list_tags(repo_root))
        update_dialog.current_tag = releases.current_tag(repo_root)
    except OSError:
        logging.exception("Cannot read local releases")

    # Each visit owns its own mailbox. A late worker can only write to its own.
    mailbox = update_dialog.mailbox = deque()
    _show_update_selection()

    def refresh():
        try:
            mailbox.append(releases.list_tags(repo_root, remote=True))
        except (OSError, subprocess.SubprocessError):
            logging.exception("Cannot refresh releases")
            mailbox.append(None)

    threading.Thread(target=refresh, daemon=True).start()


def _poll_update():
    global update_in_progress, update_process
    if shutting_down or sleep_mode or (not update_mode and update_process is None):
        update_dialog.reset_selection()
        return
    if update_process is not None:
        status = update_process.poll()
        if status is not None:
            # Successful installation stops this process. A surviving scanner
            # must let the operator retry after a refused or failed launch.
            update_process = None
            update_in_progress = False
            if status == 75:
                show_update_screen([_("update.busy"), _("update.retry")])
            else:
                logging.error("Update ended before scanner shutdown (%s)", status)
                show_update_screen([_("update.failed"), _("update.could-not-start")])
        return
    if update_dialog.mailbox:
        tags = update_dialog.mailbox.popleft()
        update_dialog.mailbox = None
        update_dialog.set_tags(tags or ())
        if tags is None:
            update_dialog.error = _("update.could-not-start")
        if not update_dialog.choice:
            _show_update_selection()
    if update_dialog.preview:
        size = update_dialog.preview.popleft()
        update_dialog.preview = None
        if size is None:
            update_dialog.dismiss_confirmation()
            update_dialog.error = _("update.could-not-start")
        else:
            update_dialog.download = size
        _show_update_selection()
    if update_dialog.deadline is not None and time.monotonic() >= update_dialog.deadline:
        download = update_dialog.download
        choice = update_dialog.choice
        ready = choice and choice in update_dialog.tags and _update_ready()
        update_dialog.reset_selection()
        if ready:
            _start_update(choice, download)


def _move_update_selection(step):
    if not update_mode or update_dialog.deadline or update_in_progress:
        return
    if update_dialog.preview is not None:
        return
    update_dialog.move(step)
    _show_update_selection()


def _update_ready():
    try:
        if (state.scanning or state.transfer.draining or logs_in_progress or unpair_in_progress
                or shutting_down or sleep_mode or not update_mode or update_in_progress):
            raise ValueError("Scanner busy")
        if update_dialog.download and not _transport_stopped():
            raise ValueError("Cannot confirm idle transport")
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


def _start_update(choice, download=0):
    global update_in_progress, update_process
    logging.info("update: starting %s at %s", *choice)
    message = _("update.downloading") if download else _("update.please-wait")
    show_update_screen([_("update.updating", tag=choice.tag), message])
    update_script = os.path.join(os.path.dirname(__file__), "ota-updating", "update.sh")
    if shutting_down or sleep_mode or state.scanning or state.transfer.draining or not update_mode:
        return
    try:
        update_process = subprocess.Popen(
            ["sudo", "-n", "systemd-run", "--unit=filmkorn-update", "--collect",
             "--wait", "--no-ask-password", "/bin/bash", update_script, *choice, *([str(download)] if download else [])],
            cwd=repo_root,
        )
        update_in_progress = True
    except OSError:
        logging.exception("Could not launch the updater")
        show_update_screen([_("update.failed"), _("update.could-not-start")])


def _update_confirm():
    if not update_mode or update_dialog.deadline or update_in_progress or shutting_down or sleep_mode:
        return
    if update_dialog.preview is not None or update_dialog.error:
        return
    if update_dialog.press_ok():
        if _update_ready():
            update_dialog.deadline = time.monotonic() + 5.0
            show_update_screen([_("update.warning1"), _("update.warning2")])
        else:
            update_dialog.dismiss_confirmation()
        return
    choice = update_dialog.choice
    if choice and releases.newer("v1.5.0", choice.tag, development=True):
        # The first updater release is firmware-only. Look up later plans
        # off the controller thread and discard late results on Back.
        preview = update_dialog.preview = deque()

        def inspect_release():
            try:
                preview.append(releases.download_size(repo_root, choice))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                logging.exception("Cannot read the system update plan")
                preview.append(None)

        threading.Thread(target=inspect_release, daemon=True).start()
    _show_update_selection()


def _update_cancel():
    global update_mode
    if not update_mode or update_in_progress:
        return
    if update_dialog.confirmation is not None:
        update_dialog.dismiss_confirmation()
        _show_update_selection()
        return
    update_dialog.reset_selection()
    update_mode = False
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()


# --- Settings ---

def _load_awb_setting() -> int:
    # EEPROM slot 5 holds the file verbatim. All three old presets (0–2)
    # enabled white balance. Reserve 3 for Off and leave old files intact.
    try:
        with open(AWB_FILE, "rb") as f:
            return AWB_OFF if f.read().strip() == b"3" else AWB_ON
    except OSError:
        return AWB_ON

def _save_awb_setting(idx: int) -> bool:
    return _save_preference(AWB_FILE, 3 if idx == AWB_OFF else 2)


def _show_settings_page(page, labels, selected, *, title=None, note="", start_preview=True, **layout):
    global current_screen, pending_overlay, overlay_ready
    current_screen = page
    if start_preview and not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("Failed to start preview for %s: %s", page, exc)
    overlay_ready = True
    pixels = _render_page(overlays.menu, title or _(f"{page}.title"), labels,
                          button_labels=_menu_buttons(), selected=selected, note=note, **layout)
    if layout.get("private") and pixels:
        _set_private_overlay(*pixels)
    else:
        pending_overlay = pixels
        _apply_overlay_if_ready()


@dataclass
class SettingSelection:
    page: str
    selected: int
    labels: list[str]
    saved: int

    def draw(self):
        note = _("awb.hint") if self.page == "awb" else ""
        if self.page == "filmend" and self.selected == FILMEND_CONTENTS_IDX:
            note = _("filmend.contents-hint", count=EMPTY_GATE_FRAMES)
            if state.roll.first_stop_frame > EMPTY_GATE_FRAMES:
                note += " " + _("filmend.minimum", first=state.roll.first_stop_frame)
        _show_settings_page(self.page, self.labels, self.selected, checked=self.saved,
                            note=note, start_preview=self.page == "awb")


active_setting: Optional[SettingSelection] = None


def _enter_awb_mode():
    global active_setting, awb_stored_idx
    awb_stored_idx = _load_awb_setting()
    labels = [_(key) for key in AWB_OPTIONS]
    active_setting = SettingSelection("awb", awb_stored_idx, labels, awb_stored_idx)
    active_setting.draw()


def _enter_locale_mode():
    global active_setting
    codes = [code for code, name in LOCALE_OPTIONS]
    selected = codes.index(current_locale) if current_locale in codes else 0
    labels = [name for code, name in LOCALE_OPTIONS]
    active_setting = SettingSelection("locale", selected, labels, selected)
    active_setting.draw()


def _enter_filmend_mode():
    global active_setting, filmend_stored_idx
    filmend_stored_idx = _load_filmend_setting()
    labels = [_(key) for key, value in FILMEND_OPTIONS]
    active_setting = SettingSelection("filmend", filmend_stored_idx, labels, filmend_stored_idx)
    active_setting.draw()


def _save_setting(page, selected):
    global awb_stored_idx, filmend_stored_idx
    if page == "awb" and selected != awb_stored_idx:
        if not _save_awb_setting(selected):
            return False
        awb_stored_idx = selected
        if preview_zoom > 1 and not no_camera:
            camera.set_controls(_focus_controls())
    elif page == "locale":
        code = LOCALE_OPTIONS[selected][0]
        if not _save_locale_setting(code):
            return False
        _load_locale(code)
        overlay_cache.clear()
    elif page == "filmend":
        if not _save_filmend_setting(selected):
            return False
        if selected != filmend_stored_idx:
            state.reset_gate()
        filmend_stored_idx = selected
    return True


_SETTING_COMMANDS = {
    "awb": (Command.AWB_PREV, Command.AWB_NEXT, Command.AWB_CONFIRM, Command.AWB_CANCEL, Command.AWB_EXIT),
    "locale": (Command.LOCALE_PREV, Command.LOCALE_NEXT, Command.LOCALE_CONFIRM, Command.LOCALE_CANCEL,
               Command.LOCALE_EXIT),
    "filmend": (Command.FILMEND_PREV, Command.FILMEND_NEXT, Command.FILMEND_CONFIRM, Command.FILMEND_CANCEL,
                Command.FILMEND_EXIT),
}


def _setting_command(command):
    global active_setting
    setting = active_setting
    prev, following, confirm, cancel, leave = _SETTING_COMMANDS[setting.page]
    if command in (prev, following):
        step = 1 if command == following else -1
        setting.selected = (setting.selected + step) % len(setting.labels)
        setting.draw()
        return
    if command == confirm:
        if not _save_setting(setting.page, setting.selected):
            return
    elif command != cancel:
        return
    active_setting = None
    if command == confirm and setting.page == "filmend":
        _configure_controller()
    _legacy_exit(leave)
    if menu_mode or setting.page != "awb":
        _show_menu_screen()
    else:
        show_ready_to_scan()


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
    return _save_preference(TARGET_FILE, idx)


def _target_labels():
    return [_("target.usb"), "Mac", _get_target_switch_label()]


def _show_target_selection():
    note = _("target.mac-hint") if target_selected == 1 else ""
    _show_settings_page("target", _target_labels(), target_selected, checked=target_stored_idx, note=note)


def _enter_target_mode():
    global target_mode, target_selected, target_stored_idx
    logging.info("target: entering target selection menu")
    target_mode = True
    # Load and cache the stored setting once when entering menu
    target_stored_idx = _load_target_setting()
    target_selected = target_stored_idx
    _show_target_selection()


def _move_target_selection(step):
    global target_selected
    direction = "prev" if step < 0 else "next"
    if target_validation_error:
        logging.debug("target: ignoring %s navigation in validation error mode", direction)
        return
    target_selected = (target_selected + step) % len(TARGET_OPTIONS)
    logging.info("target: selected %s (%s)", TARGET_OPTIONS[target_selected][0], direction)
    _show_target_selection()


def _validate_host_target(*, writable=True) -> Optional[str]:
    """Return the blocking screen, or None if the selected Mac folder is ready."""
    if not _is_paired():
        return "no-host-computer-paired-yet"
    try:
        issue = ethernet_recovery.link_issue()
        if issue:
            return issue
        result = scan_transfer.Destination(False).probe_mac(writable=writable)
    except subprocess.TimeoutExpired:
        return "mac-unreachable"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        logging.warning("Cannot check Mac destination: %s", error)
        return "mac-check-failed"
    if result.returncode:
        logging.warning("Mac destination check failed: %s", result.stderr.strip())
        return "mac-unreachable" if result.returncode == 255 else "mac-check-failed"
    reply = result.stdout.strip()
    if reply == "ready":
        return None
    return reply if reply in overlays.MAC_ERRORS else "mac-check-failed"


def _target_text(key):
    # Only show the short drive or folder name on the scanner and Remote.
    path = Path(_read_scan_destination() or "/")
    drive = path.parts[2] if path.parts[:2] == ("/", "Volumes") and len(path.parts) > 2 else ""
    return _(key, drive=drive, folder=path.name or "/")


def _show_target_validation_error():
    global current_screen, pending_overlay, overlay_ready
    screen = overlays.SCREEN_DEFINITIONS[target_validation_error]
    lines = [_target_text(screen["title_key"]), _target_text(screen["description_key"])]
    button_labels = {2: _("btn.back")}
    current_screen = "target_validation_error"
    if not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("Target validation error: failed to start preview: %s", exc)
    pending_overlay = _render_page(overlays.update, lines, button_labels=button_labels)
    overlay_ready = True
    _apply_overlay_if_ready()

def _target_confirm():
    global target_mode, target_stored_idx, target_selected, menu_mode, target_validation_error
    if not target_mode:
        return
    
    # If we're in validation error mode, just go back to target selection
    if target_validation_error:
        target_validation_error = None
        # Ensure target_mode is still True (should be, but make it explicit)
        target_mode = True
        logging.info("target: returning to target selection from validation error (via confirm)")
        _show_target_selection()
        return
    
    if state.scanning or state.transfer.busy(RAW_DIRS_PATH):
        show_update_screen([_("screen.waiting-for-files-to-sync.title")])
        return
    logging.info("target: confirmed %s", TARGET_OPTIONS[target_selected][0])
    
    # Store previous selection in case validation fails
    previous_selected = target_stored_idx
    
    # Let users return from USB to the import instructions. The Mac route
    # stays blocked until pairing and the normal connection check succeed.
    target_value = TARGET_OPTIONS[target_selected][1]
    if target_value == 0 and not manage.legacy_pairing():
        logging.info("target: validating Host Computer connectivity...")
        show_update_screen([_("target.checking"), _("target.please-wait")])
        target_validation_error = _validate_host_target()
        if target_validation_error:
            logging.warning("target: validation failed: %s", target_validation_error)
            # Restore previous selection
            target_selected = previous_selected
            _show_target_validation_error()
            return  # Don't change target, stay in target_mode
    
    # Validation passed (or not needed), proceed with target change
    if not _save_target_setting(target_selected):
        return
    target_stored_idx = target_selected  # Update cached stored index
    target_mode = False
    target_validation_error = None
    _legacy_exit(Command.TARGET_EXIT)
    
    state.target_probe = None
    state.retry_target_at = 0
    if target_value == 2:
        _await_target(GPIO.input(5))
    else:
        switch_lsyncd_config(target_value)

    # If we came from menu, go back to menu; otherwise show ready screen
    # Note: show_ready_to_scan() will use the updated storage_location to show the correct screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

def _target_cancel():
    global target_mode, menu_mode, target_validation_error
    if not target_mode:
        return
    
    # If we're in validation error mode, go back to target selection
    if target_validation_error:
        target_validation_error = None
        # Ensure target_mode is still True (should be, but make it explicit)
        target_mode = True
        logging.info("target: returning to target selection from validation error")
        _show_target_selection()
        return
    
    logging.info("target: canceled by user")
    target_mode = False
    target_validation_error = None
    _legacy_exit(Command.TARGET_EXIT)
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
            with open(WIFI_NETWORKS_FILE, "r") as f:
                data = json.load(f)
                return data.get("networks", [])[:5]  # Limit to 5
        except (ValueError, IOError) as e:
            logging.error("wifi: failed to load networks: %s", e)
    return []

def _save_wifi_network(ssid: str):
    """Save a WiFi network to the networks file, keeping only the last 5."""
    networks = _load_wifi_networks()
    # Remove existing entry for this SSID if present
    networks = [n for n in networks if n.get("ssid") != ssid]
    # Add new entry at the beginning
    networks.insert(0, {"ssid": ssid, "timestamp": int(time.time())})
    # Keep only the last 5
    networks = networks[:5]
    if _save_preference(WIFI_NETWORKS_FILE, json.dumps({"networks": networks}, ensure_ascii=False)):
        try:
            _eeprom_pairing_mtimes[WIFI_NETWORKS_FILE] = os.path.getmtime(WIFI_NETWORKS_FILE)
        except OSError:
            pass


def _show_wifi_menu():
    networks = _load_wifi_networks()
    labels = [_("wifi.start-setup")] + [net.get("ssid", "Unknown") for net in networks]
    _show_settings_page("wifi", labels, wifi_selected, private=True,
                        note=_("wifi.configured" if networks else "wifi.no-networks"))


def _enter_wifi_mode():
    """Enter the WiFi setup menu."""
    global wifi_mode, wifi_selected
    logging.info("wifi: entering WiFi setup menu")
    wifi_mode = True
    wifi_selected = 0
    _show_wifi_menu()


def _move_wifi_selection(step):
    global wifi_selected
    if no_camera or not overlay_supported or not wifi_mode or wifi_portal_process or wifi_result_until:
        return
    menu_count = 1 + len(_load_wifi_networks())  # "Start Setup" and configured networks
    wifi_selected = (wifi_selected + step) % menu_count
    logging.info("wifi: selected item %d", wifi_selected)
    _show_wifi_menu()


def _wifi_confirm():
    global wifi_portal_process, wifi_pending_setup
    if no_camera or not overlay_supported or not wifi_mode or wifi_portal_process or wifi_result_until:
        return
    if wifi_selected:
        networks = _load_wifi_networks()
        if wifi_selected > len(networks):
            return
        ssid = networks[wifi_selected - 1]["ssid"]
        settings = {"ssid": ssid}
        lines = [_("wifi.heading"), _("wifi.connecting-to"), ssid, _("wifi.please-wait")]
    else:
        name = f"Filmkorn {secrets.token_hex(2).upper()}"
        password = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(12))
        settings = {"name": name, "password": password}
        lines = [_("wifi.heading"), _("wifi.please-wait")]
    _show_access_screen(lines)
    script = str(Path(__file__).parent / "wifi_portal/portal.py")
    try:
        process = subprocess.Popen(
            ["sudo", "-n", "/usr/bin/python3", script, "start", secrets.token_hex(16)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        wifi_portal_process = process
        process.stdin.write(json.dumps(settings) + "\n")
        process.stdin.flush()
        if "name" in settings:
            wifi_pending_setup = settings
    except OSError:
        logging.error("Wi-Fi setup could not start")
        _show_access_screen([_("wifi.error-title")])


def _wifi_cancel(*, redraw=True):
    global wifi_mode, wifi_result_until, wifi_pending_setup
    wifi_mode = False
    wifi_pending_setup = None
    wifi_result_until = None
    if wifi_portal_process and not wifi_portal_process.stdin.closed:
        try:
            wifi_portal_process.stdin.close()
        except OSError:
            pass
    if redraw:
        if menu_mode:
            _show_menu_screen()
        else:
            show_ready_to_scan()


def _poll_wifi(now):
    global wifi_portal_process, wifi_result_until, wifi_result_success, wifi_pending_setup
    if wifi_result_until and now >= wifi_result_until:
        wifi_result_until = None
        if wifi_result_success:
            _wifi_cancel()
        else:
            _show_wifi_menu()
        return
    process = wifi_portal_process
    if process is None:
        return
    if process.poll() is None:
        if wifi_pending_setup and select.select([process.stdout], [], [], 0)[0]:
            settings, wifi_pending_setup = wifi_pending_setup, None
            if process.stdout.readline() == "READY\n" and wifi_mode and not process.stdin.closed:
                _show_private_page(wifi_setup_overlay, settings["name"], settings["password"], _)
        return
    wifi_pending_setup = None
    wifi_portal_process = None
    cancelled = process.stdin.closed
    with process:
        if cancelled or not wifi_mode:
            return
        try:
            ssid = json.loads(process.stdout.read().removeprefix("READY\n")) if process.returncode == 0 else None
        except (OSError, ValueError):
            ssid = None
    wifi_result_success = bool(ssid)
    wifi_result_until = now + 2
    if ssid:
        _save_wifi_network(ssid)
        _show_access_screen([_("wifi.heading"), _("wifi.connected-to"), ssid])
    else:
        _show_access_screen([_("wifi.heading"), _("wifi.connect-failed")])


def _show_access_screen(lines):
    global current_screen, pending_overlay
    pending_overlay = None
    current_screen = "pairing" if pairing_mode else "wifi-portal"
    _show_private_page(overlays.update, lines, button_labels={2: _("btn.back")}, private=True)


def _enable_pairing_password(code, session):
    try:
        subprocess.run(["sudo", "-n", manage.OTP_HELPER, "activate", session],
                       input=code + "\n", text=True, capture_output=True, check=True, timeout=15)
        return True
    except (OSError, subprocess.SubprocessError):
        logging.error("Could not start temporary pairing access")
        return False


def _cancel_pairing_mode(redraw=True):
    global pairing_mode, pairing_session, pairing_deadline, pairing_display
    global pairing_automatic, menu_mode
    if not pairing_mode:
        return
    if pairing_display is not None:
        pairing_display.close()
        pairing_display = None
    if pairing_session:
        try:
            manage._revoke_otp(pairing_session)
        except (OSError, subprocess.SubprocessError):
            logging.error("Could not stop temporary pairing access")
            if not shutting_down:
                pairing_deadline = time.monotonic() + 2
                _show_access_screen([_("pairing.failed"), _("pairing.revoke-error")])
            return
    pairing_mode = False
    if pairing_automatic:
        pairing_automatic = menu_mode = False
        pairing_requests.close()
    pairing_session = pairing_deadline = None
    _reset_sleep_button_state()
    if redraw:
        if menu_mode:
            _show_menu_screen()
        else:
            show_ready_to_scan()


def _show_ssh(password=None):
    global current_screen
    current_screen = "ssh"
    _show_private_page(overlays.ssh, state.ssh, password, _)


def _enter_ssh():
    panel = state.panel
    if (not menu_mode or not panel or panel.event != Command.SSH_ENTER.value
            or panel.page != Page.CONNECTIONS or state.displayed_panel != (panel.page, panel.row)
            or _panel_page() != Page.CONNECTIONS or MENU_ITEMS[menu_selected] != "menu.item.ssh"
            or state.scanning or shutting_down or no_camera or not overlay_supported):
        return
    state.ssh = temporary_ssh.Access()
    password = None
    try:
        password = state.ssh.start()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        logging.error("Could not start temporary SSH access")
        if state.ssh.close():
            state.ssh.error = "ssh.failed"
    _show_ssh(password)


def _cancel_ssh(redraw=True):
    if not state.ssh:
        return
    if not state.ssh.close():
        logging.error("Could not close the temporary SSH screen")
        if not shutting_down:
            _show_ssh()
        return
    state.ssh = None
    if redraw:
        _show_menu_screen()


def _poll_access(now):
    global pairing_session
    _poll_wifi(now)
    if state.ssh:
        action = state.ssh.poll(now)
        if action == "close" or not overlay_supported:
            _cancel_ssh()
        elif action == "redraw":
            _show_ssh()
    if pairing_mode and pairing_deadline is not None and now >= pairing_deadline:
        _cancel_pairing_mode()
    elif (pairing_automatic and pairing_display and pairing_display.deferred_code
          and pairing_display.login_requested.is_set()):
        # A display request alone never starts a password login.
        pairing_session = secrets.token_hex(16)
        code = pairing_display.deferred_code
        pairing_display.deferred_code = None
        if (_can_offer_pairing() and _enable_pairing_password(code, pairing_session)
                and time.monotonic() < pairing_deadline):
            pairing_display.login_ready.set()
        else:
            _cancel_pairing_mode()


def _pairing_helper():
    helper = os.path.join(repo_root, "host-computer", "helper")
    if helper not in sys.path:
        sys.path.append(helper)
    import pairing_code
    return pairing_code


def _start_pairing_check(unit, code, deadline):
    return _pairing_helper().DisplaySession(unit, manage._host_key(), code, deadline,
                                            defer_login=pairing_automatic)


def _can_offer_pairing():
    if (shutting_down or sleep_mode or no_camera or not overlay_supported or state.scanning
            or state.calibration or state.transfer.draining
            or state.needs_setup or mcu_flash_in_progress or update_in_progress):
        return False
    try:
        with manage.idle():
            return manage.available() and not manage._pending(scanner_identity.scanner_id())
    except (OSError, ValueError, KeyError):
        return False


def _refresh_pairing_requests(paired):
    global pairing_requests
    # Unpair restarts the service before its journal disappears. Check again
    # after startup so a newly unpaired scanner can answer the first request.
    if paired:
        if pairing_requests and not pairing_automatic:
            pairing_requests.close()
            pairing_requests = None
    elif pairing_requests is None and state.startup_confirmed:
        try:
            if manage.available():
                pairing_requests = _pairing_helper().DisplayRequests(scanner_identity.scanner_id())
        except (ImportError, OSError, ValueError):
            logging.warning("Automatic pairing unavailable. Use Connections → Pair with Mac on the scanner.")


def _poll_pairing_request(now):
    if pairing_requests is None:
        return
    panel = state.panel
    if (pairing_automatic and pairing_display and panel and not panel.event
            and panel.page == Page.PAIRING and state.displayed_panel == (Page.PAIRING, 0)):
        pairing_requests.shown()
    idle = (state.startup_confirmed and panel and not panel.event and panel.page == Page.IDLE
            and not state.needs_setup and not state.scanning and not state.transfer.draining
            and not _menu_active() and not state.calibration
            and not sleep_mode and not shutting_down and not no_camera and overlay_supported
            and current_screen in ("no-host-computer-paired-yet", "no-drive-connected",
                                   "insert-film", "ready-to-scan-local", "no-usb3-drive"))
    if not pairing_requests.poll(now, idle):
        return
    if not _can_offer_pairing():
        pairing_requests.close()
        return
    # Ask the controller to enter Settings. It rejects the request during motion.
    # Only its confirmed menu event can open the private page.
    button = monitor.BUTTONS["settings"]
    try:
        arduino.write_i2c_block_data(arduino_i2c_address, Command.REMOTE_BUTTON.value,
                                     [button, button ^ 0xff])
    except OSError:
        pairing_requests.close()


def _enter_pairing_mode():
    global pairing_mode, pairing_session, pairing_deadline, pairing_display, current_screen
    if pairing_mode or no_camera or not overlay_supported:
        return
    pairing_mode = True
    pairing_deadline = time.monotonic() + 120
    try:
        unit = scanner_identity.scanner_id()
        label = manage.display_name()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        logging.error("Cannot identify the scanner for pairing")
        _show_access_screen([_("pairing.failed"), _("pairing.ssh-error")])
        return
    code = f"{secrets.randbelow(1000000):06d}"
    pairing_session = None if pairing_automatic else secrets.token_hex(16)
    if pairing_session and not _enable_pairing_password(code, pairing_session):
        _show_access_screen([_("pairing.failed"), _("pairing.ssh-error")])
        return
    try:
        pairing_display = _start_pairing_check(unit, code, pairing_deadline)
    except (OSError, ValueError, ImportError, RuntimeError):
        logging.exception("Could not start the wired pairing check")
        try:
            if pairing_session:
                manage._revoke_otp(pairing_session)
            pairing_session = None
        except (OSError, subprocess.SubprocessError):
            pairing_deadline = time.monotonic() + 2
        _show_access_screen([_("pairing.failed"), _("pairing.ssh-error")])
        return
    current_screen = "pairing"
    _show_private_page(overlays.pairing, label, unit[-6:].upper(), code, _)


def _export_logs() -> str:
    export_script = os.path.join(os.path.dirname(__file__), "scanner-helpers", "export-logs.sh")
    if not os.path.exists(export_script):
        raise FileNotFoundError(export_script)
    # Log exports also write to the queue. Exclude them during maintenance.
    fd = os.open(manage.LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        # A queued archive pins the route just like a roll. Without a
        # destination it would prevent pairing or selecting USB.
        if (state.target_failed or storage_location is None
                or (storage_location == 0 and not (ethernet_sync_ready and _is_paired()))
                or (storage_location == 1 and not _usb_checked())):
            raise RuntimeError("Connect a scan destination before exporting logs")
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
    show_update_screen([_("screen.generating-debug-log.title")])
    try:
        output_path = _export_logs()
        logging.info("logs: export saved %s", output_path)
    except Exception as exc:
        logging.exception("logs: export failed: %s", exc)
    finally:
        logs_in_progress = False
        logs_mode = False
        _legacy_exit(Command.LOGS_EXIT)
        # If we came from menu, go back to menu; otherwise show ready screen
        if menu_mode:
            _show_menu_screen()
        elif last_status_screen:
            show_screen(last_status_screen)
        else:
            show_ready_to_scan()

def _enter_unpair_mode():
    global unpair_mode, unpair_confirmation_selected
    logging.info("unpair: entering unpair confirmation mode")
    unpair_mode = True
    unpair_confirmation_selected = 0  # Default to "No"
    _show_unpair_confirmation()

def _show_unpair_confirmation():
    _show_settings_page("unpair_confirm", [_("btn.cancel"), _("menu.item.factory-reset")],
                        unpair_confirmation_selected, title=_("unpair.title"),
                        note=_("unpair.detail"), warning=1)


def _move_unpair_selection(step):
    global unpair_confirmation_selected
    if not unpair_mode:
        return
    unpair_confirmation_selected = (unpair_confirmation_selected + step) % 2
    logging.info("unpair: selected %s", "No" if unpair_confirmation_selected == 0 else "Yes")
    _show_unpair_confirmation()


def _reset_settings():
    """Repeat interrupted cleanup on the original scanner before restoring any settings."""
    with manage.idle(resetting=True):
        marker = manage.SSH / "filmkorn_reset"
        identifier = scanner_identity.scanner_id().encode("ascii")
        if marker.exists():
            if marker.read_bytes() != identifier:
                raise ValueError("The unfinished reset belongs to a different scanner.")
        else:
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            manage._write(marker, identifier)
        settings_backup.clear(arduino)
        monitor.change_control(display, False, factory_reset=True)
        manage.factory_reset()
        subprocess.run(["sudo", "-n", "/usr/bin/python3", str(Path(__file__).parent /
                        "wifi_portal/portal.py"), "reset"], check=True, timeout=60)
        preferences = (EXPOSURE_LOCK_FILE, AWB_FILE, TARGET_FILE, MCU_HEX_HASH_FILE, update_notice.CACHE,
                       WIFI_NETWORKS_FILE, MOTOR_CALIB_FILE, FILMEND_FILE, BOARD_REV_FILE, LOCALE_FILE)
        for path in preferences:
            Path(path).unlink(missing_ok=True)
        if any(os.path.lexists(path) for path in (*preferences, *PAIRING_FILES)):
            raise OSError("Some scanner settings remain on disk")
        # Disarm and check both defaults. Only a fresh startup may arm the controller.
        token = secrets.randbelow(0xffffffff) + 1
        mode = FILMEND_OPTIONS[FILMEND_DEFAULT_IDX][1]
        _transport_write(Command.CONFIGURE, token, bytes([MOTOR_CALIB_DEFAULT, mode]))
        status = _read_transport_status()
        if (not status or status.armed or (status.token, status.duty, status.mode)
                != (token, MOTOR_CALIB_DEFAULT, mode)):
            raise ValueError("Could not verify the controller defaults")
        marker.unlink()


def _unpair_confirm():
    global unpair_in_progress
    if not unpair_mode:
        return
    if current_screen != "unpair_confirm":
        _enter_unpair_mode()
        return
    if unpair_confirmation_selected == 0:
        _unpair_cancel()
        return
    if state.scanning or state.transfer.busy(RAW_DIRS_PATH) or update_in_progress or update_dialog.deadline:
        show_update_screen([_("screen.waiting-for-files-to-sync.title")])
        return
    unpair_in_progress = True
    try:
        _reset_settings()
    except (OSError, ValueError, subprocess.SubprocessError):
        logging.exception("Factory reset stopped")
        unpair_in_progress = False
        show_update_screen([_("reset.failed")])
        if not (manage.SSH / "filmkorn_reset").exists():
            return
        sleep(3)
    # Restart through systemd so no old workers, menus or camera controls survive.
    # An interrupted reset retries before opening the camera or the remote.
    raise SystemExit(75)


def _unpair_cancel():
    global unpair_mode
    logging.info("unpair: canceled by user")
    unpair_mode = False
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()


def _show_group(page, row):
    global MENU_ITEMS, menu_selected
    state.menu_group = page
    MENU_ITEMS = MENU_GROUPS[page]
    menu_selected = row
    _show_menu_screen()


def _show_menu_screen():
    global idle_since
    idle_since = None
    group = state.menu_group
    page = GROUP_PAGES[group]
    values = {}
    layout = {}
    note = ""
    if group == Page.MAIN:
        values = {
            "menu.item.preview-wb": _(AWB_OPTIONS[_load_awb_setting()]),
            "menu.item.scan-target": _target_labels()[_load_target_setting()],
            "menu.item.language": _("locale.name"),
            "menu.item.transport": _("transport.summary"),
            "menu.item.maintenance": _("maintenance.summary"),
            "menu.item.connections": _("connections.summary"),
            "menu.item.remote": _("remote.summary"),
        }
        if MENU_ITEMS == MENU_GROUPS[Page.MAIN]:
            layout["groups"] = (3, 5)
        if _backup_incomplete:
            note = _("settings.backup-error")
    elif group == Page.MAINTENANCE:
        layout.update(groups=(2,), warning=2)
        note = _(("maintenance.update", "maintenance.logs", "unpair.detail")[menu_selected])
    elif group == Page.CONNECTIONS:
        values["menu.item.start-pairing"] = "Ethernet"
        note = _("ssh.hint" if MENU_ITEMS[menu_selected] == "menu.item.ssh" else "connections.hint")
    elif group == Page.CALIBRATE:
        note = _("motor.warning")
    elif group == Page.TRANSPORT:
        note = _("transport.hint")
    notice = state.notices.current
    if notice:
        badge = _("update.available", tag=notice.tag)
        values["menu.item.maintenance"] = values["menu.item.firmware-update"] = badge
        if "menu.item.firmware-update" in MENU_ITEMS:
            layout["highlights"] = _release_highlights(notice, MENU_ITEMS.index("menu.item.firmware-update"))
    if "menu.item.filmend-sensor" in MENU_ITEMS:
        mode = _load_filmend_setting()
        values["menu.item.filmend-sensor"] = _("filmend.contents-summary" if mode == FILMEND_CONTENTS_IDX
                                               else FILMEND_OPTIONS[mode][0])
    title = {Page.MAIN: "menu.title", Page.CALIBRATE: "menu.item.calibrate-motor"}.get(group, "menu.item." + page)
    _show_settings_page(page, [_(item) if item else "—" for item in MENU_ITEMS], menu_selected,
                        title=_(title), values=[values.get(item) for item in MENU_ITEMS],
                        branches=group != Page.CALIBRATE, note=note, **layout)


def _enter_menu_mode(item_count):
    global menu_mode, menu_selected, MENU_ITEMS, remote_panel, pairing_automatic, idle_since
    state.menu_group = Page.MAIN
    MENU_ITEMS = MENU_GROUPS[Page.MAIN]
    if item_count != len(MENU_ITEMS):
        # Direct commands from older sketches still use their original flat rows.
        MENU_ITEMS = LEGACY_MENU_ITEMS.copy()
        if item_count in (0, 12):
            MENU_ITEMS.insert(2, None)
        if item_count:
            MENU_ITEMS.append("menu.item.remote")
    remote_panel = None
    logging.info("menu: entering menu mode")
    menu_mode = True
    menu_selected = 0
    if (pairing_requests and pairing_requests.waiting and time.monotonic() < pairing_requests.deadline
            and _can_offer_pairing()):
        pairing_automatic = True
        idle_since = None
        _enter_pairing_mode()
        return
    _show_menu_screen()


def _menu_active():
    return (menu_mode or update_mode or pairing_mode or active_setting is not None
            or target_mode or wifi_mode or unpair_mode or logs_mode)


def _discard_menu():
    global menu_mode, remote_panel, update_mode, active_setting, pending_overlay, menu_selected, MENU_ITEMS
    global target_mode, unpair_mode, logs_mode
    _cancel_pairing_mode(redraw=False)
    _cancel_ssh(redraw=False)
    if pairing_mode or state.ssh:
        # Keep the error visible until the loop can verify revocation.
        return False
    update_dialog.reset_selection()
    menu_mode = False
    state.menu_group = Page.MAIN
    MENU_ITEMS = MENU_GROUPS[Page.MAIN]
    menu_selected = 0
    remote_panel = None
    update_mode = False
    unpair_mode = False
    active_setting = None
    target_mode = logs_mode = False
    if wifi_mode:
        _wifi_cancel(redraw=False)
    state.overlay_retry = pending_overlay = None
    return True


def _recover_stale_menu():
    if update_in_progress or unpair_in_progress or logs_in_progress:
        return
    if target_mode and target_validation_error:
        if state.panel:
            state.needs_setup = True
        else:
            _legacy_exit(Command.TARGET_REENTER)
        return
    logging.warning("Rejected scan after missed menu exit")
    _exit_menu_mode()


def _exit_menu_mode():
    if update_in_progress or unpair_in_progress or logs_in_progress:
        return
    if target_mode and target_validation_error:
        _target_cancel()
        return
    if _discard_menu():
        show_ready_to_scan()


def _move_menu_selection(step):
    global menu_selected
    if not menu_mode:
        return
    menu_selected = (menu_selected + step) % len(MENU_ITEMS)
    logging.info("menu: selected item %d: %s", menu_selected, MENU_ITEMS[menu_selected])
    _show_menu_screen()


def _remote_menu(command):
    global remote_panel, current_screen, pending_overlay
    if not menu_mode or state.scanning or no_camera or camera is None or not overlay_supported:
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
    _show_private_page(remote_panel.render, _)


def _show_private_page(render, *args, **kwargs):
    # Keep both sizes out of pending_overlay, the HTTP mirror and the public caches.
    pixels = _render_page(render, *args, local_only=True, **kwargs)
    if pixels:
        _set_private_overlay(*pixels)


def _set_private_overlay(overlay, panel=None):
    global pending_overlay
    pending_overlay = None
    state.preview_panel = state.preview_fallback = None
    display.controls.suspend()
    if state.ssh:
        display.screen(mode=monitor.SSH_SCREEN)
    elif pairing_mode:
        display.screen(mode=monitor.PAIRING_SCREEN)
    elif wifi_mode:
        display.screen(mode=monitor.WIFI_SCREEN)
    else:
        display.screen(mode=monitor.PRIVATE_SCREEN)
    _apply_hdmi(overlay, panel)


def _set_overlay(overlay, panel=None):
    if remote_panel is not None:
        return
    if pairing_mode or wifi_mode or state.ssh:
        _set_private_overlay(overlay, panel)
        return
    if state.transfer.draining and preview_size:
        overlay, panel = _with_transfer_progress(overlay, panel)
    display.controls.local_only = (
        current_screen in ("update", "update_confirm", "unpair_confirm", "calibrate") or
        (current_screen == GROUP_PAGES[state.menu_group] and MENU_ITEMS[menu_selected] in LOCAL_ACTIONS)
    )
    if current_screen:
        state.preview_panel = state.preview_fallback = None
        display.screen(panel.pixels if panel else None, "Menu" if menu_mode else "Status",
                       menu_page=current_screen if menu_mode else None)
    else:
        if isinstance(panel, overlays.PreviewPanel):
            panel.update_histogram(_preview_histogram())
        state.preview_panel = panel
        state.preview_fallback = overlay
        # Live margins change in place. HTTP readers keep an immutable snapshot.
        display.screen(panel.pixels.copy() if panel else None, "Scanning" if state.scanning else "Preview")
    _apply_hdmi(overlay, panel)


def _with_transfer_progress(overlay, panel):
    usb = storage_location == 1
    count = state.transfer.pending_count
    filename = ""
    try:
        pending = scan_transfer.ERROR.read_text().splitlines()
        if pending:
            filename = Path(pending[0]).name
    except OSError:
        pass
    short = label = str(count or "…")
    if filename:
        label += f" · {filename} · " + _("screen.storage-error.title")
    overlay = overlays.transfer(overlay, label, size=preview_size, usb=usb, on_page=bool(current_screen))
    if panel is None:
        return overlay, None
    if current_screen in ("waiting-for-files-to-sync", "storage-error"):
        page = overlays.transfer_page(current_screen, _, name=display.name, version=current_version_label,
                                      usb=usb, count=count, filename=filename)
        panel = overlays.Panel(page)
    elif current_screen:
        # Preserve a more urgent warning and keep Settings usable while files drain.
        page = overlays.transfer(panel.pixels, short, size=overlays.PANEL_SIZE, usb=usb,
                                 on_page=True, warning=bool(filename))
        panel = overlays.Panel(page)
    elif isinstance(panel, overlays.PreviewPanel):
        panel.show_transfer(short, usb)
    return overlay, panel


def _preview_histogram():
    capture = state.flat_capture
    source = capture.preview if capture else raw_preview
    return source.current_histogram() if source and preview_zoom == 1 else None


def _show_panel(panel, *, refresh=False):
    try:
        state.wide_output.show_panel(panel.pixels)
        return True
    except Exception as exc:
        if not refresh and isinstance(exc, RuntimeError) and "Overlays not supported" in str(exc):
            raise
        logging.exception("Cannot display the wide HDMI overlay. Using the camera area")
        state.wide_output = None
        return False


def _refresh_panel(panel):
    display.screen(panel.pixels.copy(), display.mode)
    if not state.wide_output or not overlay_supported or state.overlay_retry:
        return
    if not _show_panel(panel, refresh=True):
        _apply_hdmi(state.preview_fallback)


def _apply_hdmi(overlay, panel=None):
    global overlay_supported, overlay_retry_count
    # The monitor already has the logical page. Only retry the local pixels,
    # including a private page or a request to clear the previous overlay.
    state.overlay_retry = state.displayed_panel = None
    if no_camera or shutting_down or sleep_mode:
        return
    if overlay_ready and preview_started and overlay_supported:
        try:
            if panel is None or not state.wide_output or not _show_panel(panel):
                camera.set_overlay(overlay)
        except RuntimeError as exc:
            if "Overlays not supported" not in str(exc):
                raise
            overlay_retry_count += 1
            if overlay_retry_count >= 10:
                overlay_supported = False
                logging.error("Cannot display scanner controls on HDMI")
        else:
            overlay_retry_count = 0
            page = _panel_page()
            if overlay is not None or page == Page.IDLE:
                state.displayed_panel = (page, menu_selected if menu_mode else 0)
            if not (pairing_mode or wifi_mode or remote_panel or state.ssh):
                if not state.panel or (not state.panel.event and page == state.panel.page):
                    display.controls.suspended = False
            return
    display.controls.suspend()
    if overlay_supported:
        state.overlay_retry = (time.monotonic() + 0.5, overlay, panel)


def _poll_overlay():
    if state.overlay_retry and time.monotonic() >= state.overlay_retry[0]:
        _apply_hdmi(*state.overlay_retry[1:])
    panel = state.preview_panel
    if (isinstance(panel, overlays.PreviewPanel) and preview_zoom == 1 and not state.scanning
            and not current_screen and not sleep_mode and not shutting_down and display.mode == "Preview"):
        if (state.wide_output or display.watching) and panel.update_histogram(_preview_histogram()):
            _refresh_panel(panel)


def _apply_overlay_if_ready():
    global pending_overlay
    if pending_overlay is None and menu_mode:
        # The same page and row may now mean Yes instead of No.
        state.displayed_panel = state.overlay_retry = None
        display.controls.suspend()
        return
    if pending_overlay is None or shutting_down or sleep_mode or no_camera:
        return
    pixels, pending_overlay = pending_overlay, None
    _set_overlay(*pixels)


def _scan_panel():
    if not state.scanning:
        return None
    panel = state.preview_panel
    if not isinstance(panel, overlays.ScanPanel):
        panel = overlays.ScanPanel(usb=storage_location == 1)
    if last_fps_label:
        panel.set_fps(last_fps_label)
    return panel


def clear_overlay():
    global pending_overlay, current_screen
    if no_camera:
        return
    pending_overlay = None
    current_screen = None
    _set_overlay(None, _scan_panel())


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
    current_screen = "ethernet-warning"
    pending_overlay = _render_page(overlays.update, lines, button_labels=button_labels)
    overlay_ready = True
    _apply_overlay_if_ready()


def _usb_power_notice():
    if not state.usb_power_limited:
        return None
    # A drive that cannot power up may never become the active destination.
    target = storage_location if storage_location is not None else state.requested_target
    if target != 1:
        state.usb_notice_until = None
        return None
    if (current_screen not in USB_NOTICE_SCREENS or state.scanning or state.transfer.draining
            or power_warning_active or preview_zoom or sleep_mode):
        return None
    # None starts a new USB selection. Zero keeps a dismissed notice hidden.
    if state.usb_notice_until is None:
        state.usb_notice_until = time.monotonic() + USB_NOTICE_SECONDS
    if state.usb_notice_until:
        return _("usb.limit"), _("usb.limit-hint")


def _render_scan_overlay():
    global pending_overlay
    if _menu_active():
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
    is_status = current_screen in STATUS_SCREENS or current_screen == "no-usb3-drive"
    show_resolution = is_status and current_screen not in overlays.MAC_ERRORS
    shutter = None
    if show_shutter and last_shutter_value is not None:
        shutter = _format_shutter_speed(last_shutter_value)
    badges = dict(
        fps=last_fps_label if state.scanning else None,
        resolution=last_resolution_label if show_resolution else None,
        shutter=shutter,
        locked=shutter is not None and state.locked_pot is not None,
        flat=shutter is not None and state.flat_dng is not None,
        version=current_version_label if is_status else None,
        status_page=current_screen if not state.scanning and current_screen in overlays.SCREEN_DEFINITIONS else None,
        notice=state.notice_text if current_screen in NOTICE_SCREENS and not state.transfer.draining else "",
        usb_notice=_usb_power_notice(),
        usb=storage_location == 1 if is_status else None,
    )
    base = overlay_cache.get(current_screen) if current_screen else None
    overlay = overlays.scan(base, size=preview_size, **badges)
    panel = _scan_panel() if not current_screen else None
    if current_screen:
        wide = overlay_cache.get((current_screen, overlays.PANEL_SIZE))
        if wide is not None:
            panel = overlays.Panel(wide if state.scanning else overlays.scan(wide, size=overlays.PANEL_SIZE, **badges))
    pending_overlay = overlay, panel
    _apply_overlay_if_ready()


def update_fps_overlay(avg_fps: float):
    global last_fps_label
    label = f"{avg_fps:.1f} fps"
    if (label == last_fps_label and display.mode == "Scanning"
            and state.preview_fallback is not None and pending_overlay is None):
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

def _show_pairing_restart():
    """Keep the local display useful until the DRM preview can show the host check."""
    try:
        # A pairing or folder change keeps its journal until the service is ready.
        # Unpair removes the owner before restarting.
        if not (manage.SSH / manage.JOURNAL).is_file() or not (manage.SSH / manage.OWNER).is_file():
            return False
        _load_locale(_load_locale_setting())
        console_display.framebuffer(lambda size: overlays.status("connecting-mac", _, size=size))
        logging.info("Displayed Mac connection screen during startup")
    except Exception as exc:
        # A missing framebuffer or a different console format must never stop startup.
        logging.info("Using text for the Mac connection screen (%s)", type(exc).__name__)
        try:
            console_display.text(_("pairing.connecting"), _("pairing.restarting"))
        except OSError:
            return False
    return True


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


def _reset_panel():
    global current_screen, menu_mode, target_mode, preview_zoom, raw_preview, pending_overlay
    if pairing_requests is not None:
        pairing_requests.close()
    if _menu_active():
        if not _discard_menu():
            return False
        state.displayed_panel = None
        current_screen = None
    display.controls.ready = False
    display.controls.reset()
    state.panel = state.setup_request = None
    state.overlay_retry = pending_overlay = None
    state.preview_panel = state.preview_fallback = None
    if preview_zoom:
        preview_zoom = 0
        raw_preview = None
        if camera_running:
            _apply_zoom()
    # A rejected destination still needs a decision after a reset.
    if target_validation_error:
        menu_mode = target_mode = True
    return True


def _enter_sleep_mode():
    global sleep_mode, preview_started, camera_running
    global preview_zoom, raw_preview, shutter_speed
    if (shutting_down or mcu_flash_in_progress or update_in_progress or state.scanning
            or logs_in_progress or state.transfer.busy(RAW_DIRS_PATH)
            or (state.target_probe and state.target_probe.is_alive()
                and not (state.target_probe.target and USB_CHECKING.exists()))):
        logging.info("Sleep deferred until file transfer finishes")
        return
    if not _reset_panel():
        return
    state.needs_setup = True
    # The Power button grounds SCL. Reset the controller without needing
    # an I²C transaction, then let it boot without sending CONFIGURE or ARM.
    try:
        GPIO.output(UC_POWER_GPIO, GPIO.LOW)
    except Exception:
        logging.exception("Cannot switch off the controller for sleep")
        show_screen("controller-error")
        return
    restart_at = time.monotonic() + 0.1
    logging.info("Entering sleep mode")
    state.pairing_drive = None
    state.displayed_panel = None
    state.target_probe = None
    state.target_failed = True
    state.host_error_screen = None
    state.retry_target_at = 0
    shutter_speed = None
    state.manual_pot = None
    state.reset_gate()
    state.calibration = None
    state.locked_pot = None
    state.pot_movement = 0
    state.exposure_notice_until = 0
    preview_zoom = 0
    raw_preview = None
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
    state.wide_output = None
    sleep_mode = True
    display.controls.ready = False
    display.controls.reset()
    display.screen(mode="Going to sleep…")
    sleep(max(0, restart_at - time.monotonic()))
    try:
        GPIO.output(UC_POWER_GPIO, GPIO.HIGH)
        state.standby_deadline = time.monotonic() + UC_STATUS_TIMEOUT_S
    except Exception:
        state.standby_deadline = None
        logging.exception("Panel wake unavailable")
    subprocess.run(
        ["sudo", "systemctl", "start", "filmkorn-sleep.service"],
        check=False,
    )
    display.screen(mode="Asleep")


def _panel_wake_requested(now):
    if state.standby_deadline is None:
        return False
    panel = _read_panel_status()
    if panel and panel.session == 0 and panel.event in (Command.STANDBY.value, Command.WAKE.value):
        state.standby_deadline = now + UC_STATUS_TIMEOUT_S
        return panel.event == Command.WAKE.value
    # A configured controller must never stay powered behind a blank display.
    # Allow for boot and occasional missed reads before reverting to power-off.
    if panel is not None or now >= state.standby_deadline:
        logging.warning("No confirmed standby. Only Power and remote wake remain available")
        try:
            GPIO.output(UC_POWER_GPIO, GPIO.LOW)
            state.standby_deadline = None
        except Exception:
            logging.exception("Cannot switch off the controller")
    return False


def _exit_sleep_mode():
    global overlay_ready, overlay_supported, overlay_retry_count, sleep_mode
    global last_usb_power_check, idle_since, current_screen
    logging.info("Waking up")
    display.screen(mode="Waking up…")
    _reset_panel()
    state.needs_setup = True
    idle_since = None
    # The wake unit owns the optional framebuffer, vcgencmd and backlight.
    try:
        result = subprocess.run(["sudo", "systemctl", "start", "filmkorn-wake.service"], check=False)
        if result.returncode:
            logging.warning("Wake service exited with status %s", result.returncode)
    except OSError:
        logging.exception("Cannot start the wake service")
    try:
        GPIO.output(UC_POWER_GPIO, GPIO.HIGH)
    except Exception:
        logging.exception("Cannot power the controller")
        display.screen(mode="Asleep")
        return
    state.standby_deadline = None
    state.wake_deadline = time.monotonic() + UC_STATUS_TIMEOUT_S
    if not no_camera and camera is not None:
        if preview_started:
            try:
                camera.stop_preview()
            except Exception:
                pass
        try:
            camera_start()
            _apply_camera_controls()
            _apply_zoom()
            overlay_supported = True
            overlay_ready = True
        except Exception:
            logging.exception("Cannot restore camera after wake")
            _camera_offline()
    elif no_camera:
        display.screen(mode="No camera connected")
        _show_tty_warning("No Camera Connected")
    overlay_retry_count = 0
    # The initialization reply supplies the current film and exposure state.
    current_screen = "no-camera-connected" if no_camera else None
    sleep_mode = False
    _clear_usb_speed_warning()
    last_usb_power_check = 0.0
    if power_warning_active:
        _check_usb_power_warning(after_wake=True)


def _poll_sleep_button(now: float) -> bool:
    global last_sleep_button_state, last_sleep_button_change, last_sleep_toggle
    global sleep_button_armed
    button_state = GPIO.input(26)
    if button_state != last_sleep_button_state:
        last_sleep_button_state = button_state
        last_sleep_button_change = now
    if last_sleep_button_state == 1:
        sleep_button_armed = True
        if sleep_mode and not shutting_down and not mcu_flash_in_progress:
            remote = display.controls.take_wake(display.context)
            if remote or _panel_wake_requested(now):
                last_sleep_toggle = now
                logging.info("Wake requested from the %s", "remote" if remote else "panel")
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
        try:
            _reconfigure_camera(_raw_size())
        except Exception:
            # START may run before the idle poll. Retry even if the switch
            # stays put or the operator moves it back to its previous setting.
            current_resolution_switch = None
            raise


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
    scan_dng.check_raw_config(camera.camera_configuration(), raw_size)
    preview_size = camera.camera_configuration().get("main", {}).get("size", preview_size)
    _apply_camera_controls()
    default_scaler_crop = None
    camera_start()
    _apply_zoom()
    overlay_ready = True
    overlay_supported = True
    if overlay_snapshot is not None:
        _set_overlay(*overlay_snapshot)
    if current_screen:
        show_screen(current_screen)
    elif preview_zoom > 1:
        _show_zoom_badge()
    elif preview_zoom == 1:
        _show_preview_shutter()


def _film_sensor(empty):
    _cancel_flat()
    if FILMEND_OPTIONS[filmend_stored_idx][1] == SENSOR_DISABLED:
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

class TargetOutcome(enum.Enum):
    BUSY = enum.auto()
    WAITING = enum.auto()
    FAILED = enum.auto()
    ACTIVE = enum.auto()


class _TargetProbe(threading.Thread):
    """Probe only. The controller loop owns target changes and service restarts."""
    def __init__(self, target, *, recheck=False):
        super().__init__(daemon=True)
        self.recheck = recheck
        self.target = target
        self.available = False
        self.error_screen = None

    def run(self):
        try:
            if self.target:
                self.available = _ensure_usb_mount()
            else:
                self.error_screen = _validate_host_target(writable=not self.recheck)
                self.available = self.error_screen is None
        except (OSError, ValueError, subprocess.SubprocessError):
            logging.exception("Cannot check scan target")


def _poll_target(now):
    if (state.scanning or sleep_mode or shutting_down
            or state.transfer.busy(RAW_DIRS_PATH) or _menu_active()):
        return TargetOutcome.BUSY
    route = _selected_route()
    probe = state.target_probe
    if probe and probe.target != route:
        # A USB check can take minutes. Only the selected probe may activate a target.
        state.target_probe = probe = None
    if route and USB_CHECKING.exists():
        state.retry_target_at = 0
        return _await_target(route)
    if probe:
        if probe.is_alive():
            return TargetOutcome.WAITING
        state.target_probe = None
        if probe.available:
            if not route and storage_location == 0 and not state.target_failed:
                return TargetOutcome.ACTIVE
            return switch_lsyncd_config(route)
        if not route:
            state.host_error_screen = probe.error_screen or "mac-check-failed"
            _await_target(route)
    if route == storage_location and not state.target_failed:
        if route and _usb_checked():
            return TargetOutcome.ACTIVE
        if not route and _is_paired():
            # A ready Mac can lose its drive while the scanner waits for film.
            if now >= state.recheck_mac_at and current_screen in NOTICE_SCREENS:
                state.recheck_mac_at = now + 10
                state.target_probe = _TargetProbe(0, recheck=True)
                state.target_probe.start()
            return TargetOutcome.ACTIVE
    if route and current_screen == "checking-filesystem" and _usb_checked():
        return switch_lsyncd_config(route)
    if now < state.retry_target_at and route == state.requested_target and state.target_failed:
        return TargetOutcome.WAITING
    state.retry_target_at = now + 3
    _await_target(route)
    if route or _is_paired():
        state.target_probe = _TargetProbe(route)
        state.target_probe.start()
    return TargetOutcome.WAITING


def _usb_wait_screen():
    if USB_CHECKING.exists():
        return "checking-filesystem"
    return "usb-check-failed" if USB_FAILED.exists() else "no-drive-connected"


def _unpaired_screen():
    pairing = manage.legacy_pairing()
    if not pairing:
        return "no-host-computer-paired-yet"
    if USB_CHECKING.exists():
        return "checking-filesystem"
    if state.pairing_drive is True:
        return "pairing-ready"
    if state.pairing_drive is False or USB_FAILED.exists():
        return "pairing-copy-failed"
    return "pairing-import" if manage.pairing_app_copied(pairing) else "pairing-update"


def _refresh_usb_resources(paired, **options):
    def showing_instructions():
        return (state.requested_target == 0
                and (current_screen in overlays.PAIRING_MIGRATION_SCREENS or current_screen == "checking-filesystem")
                and not _menu_active() and not state.transfer.draining)

    pairing = None if paired else manage.legacy_pairing()
    if pairing and showing_instructions():
        options["on_start"] = lambda: show_screen("pairing-copying")
    result = sync_usb_resources(paired, **options)
    if pairing and result and state.pairing_drive is not True:
        manage.pairing_app_copied(pairing, remember=True)
    state.pairing_drive = result if pairing else None
    if showing_instructions():
        _await_target(0)


def _await_target(route):
    global storage_location, ethernet_sync_ready, ready_to_scan
    state.requested_target = route
    storage_location = None
    ready_to_scan = False
    ethernet_sync_ready = False
    state.target_failed = True
    if route:
        state.host_error_screen = None
        screen = _usb_wait_screen()
    elif not _is_paired():
        state.host_error_screen = None
        screen = _unpaired_screen()
    else:
        # Keep Start blocked throughout the probe. Show an error only after
        # a failure, and keep it visible during subsequent retries.
        screen = state.host_error_screen or "checking-host"
    if current_screen != screen and not _menu_active():
        logging.info("Waiting for scan destination: %s", screen)
        show_screen(screen)
    return TargetOutcome.WAITING


def _roll_conflict():
    return os.path.exists(os.path.join(RAW_DIRS_PATH, scan_transfer.CONFLICT))


def _check_roll_conflict():
    if _roll_conflict():
        if state.scanning:
            state.stop_scan()
        if not _menu_active() and current_screen != "roll-conflict":
            show_screen("roll-conflict")
        return True
    if not state.scanning and current_screen == "roll-conflict" and not state.transfer.busy(RAW_DIRS_PATH):
        show_ready_to_scan()
    return False


def _selected_route():
    value = TARGET_OPTIONS[_load_target_setting()][1]
    return GPIO.input(5) if value == 2 else value


def _refresh_scan_count():
    # Sample only names in this roll's RAM folder on the one-second service tick.
    # Reading the counter must never change the transfer lock or the drain state.
    panel = state.preview_panel
    if (not isinstance(panel, overlays.ScanPanel) or not state.roll.path_pattern
            or not (state.wide_output or display.watching)):
        return
    try:
        names = os.listdir(os.path.dirname(state.roll.path_pattern))
        count = sum(1 for name in names if scan_transfer.FRAME.fullmatch(name))
    except OSError:
        count = None
    if panel.update_pending(count):
        _refresh_panel(panel)


def _poll_transfer():
    if sleep_mode or shutting_down:
        return
    if state.scanning:
        _refresh_scan_count()
        return
    transfer = state.transfer
    try:
        status = transfer.poll(RAW_DIRS_PATH)
    except OSError:
        show_screen("storage-error")
        return
    if status == DrainStatus.PENDING:
        if not _menu_active():
            show_screen(current_screen if current_screen in SCAN_BLOCKING_SCREENS else "waiting-for-files-to-sync")
        return
    if status == DrainStatus.NEEDS_SYNC:
        # Keep polling the controller while the kernel finishes writing.
        if current_screen == "waiting-for-files-to-sync" or current_screen in SCAN_BLOCKING_SCREENS:
            show_screen(current_screen)
        transfer.start_sync()
        return
    if status == DrainStatus.SYNC_FAILED:
        show_screen("storage-error")
        return
    if status != DrainStatus.SYNCED:
        return
    with _target_lock:
        transfer.finish_drain()
        route = _selected_route()
        if transfer.recovering or route != storage_location:
            transfer.recovering = False
            state.target_failed = True
            state.retry_target_at = 0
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
        return
    if state.target_failed:
        ready_to_scan = False
        if state.transfer.draining:
            show_screen("waiting-for-files-to-sync")
        else:
            _await_target(_selected_route())
        return
    ready_to_scan = True
    if storage_location == 1:
        screen = "ready-to-scan-local"
    elif storage_location == 0:
        screen = "ready-to-scan-net"
    else:
        screen = "ready-to-scan"
    show_screen(screen)
    if last_shutter_value is not None:
        update_shutter_overlay(last_shutter_value)

def camera_start():
    global camera_running, preview_started, default_scaler_crop
    if no_camera or camera_running:
        return
    if not preview_started:
        preview = PanelPreview()
        state.preview_panel = state.preview_fallback = None
        state.wide_output = preview if preview.wide else None
        camera.start_preview(preview)
        camera.start()
        if default_scaler_crop is None:
            info = camera.capture_metadata(wait=False).get_result(timeout=2.5)
            default_scaler_crop = info.get("ScalerCrop")
        preview_started = True
        camera_running = True
        return
    camera.start()
    camera_running = True

def _cancel_flat():
    if state.flat_capture is not None:
        state.flat_capture = None
        _apply_exposure()
        if preview_zoom == 1 and current_screen is None and not state.scanning and not state.calibration:
            _show_preview_shutter(confirm=bool(state.exposure_notice_until))


def _discard_flat():
    _cancel_flat()
    if state.flat_dng is None:
        return
    state.flat_dng = None
    if preview_zoom == 1 and current_screen is None and not state.calibration:
        _show_preview_shutter()


def _poll_flat():
    if (not state.gate_empty or preview_zoom != 1 or current_screen or state.scanning
            or sleep_mode or state.calibration or raw_preview is None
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
        return
    elif capture.next_shutter is not None:
        trial = FlatCapture(capture.next_shutter, capture.meter)
    else:
        return
    # Keep the last plot on screen while the next exposure settles. Each
    # trial still needs a fresh sensor reading before it can advance.
    if capture is not None:
        trial.preview.previous = capture.preview.current_histogram()
    camera.set_controls({**_exposure_controls(), "ExposureTime": trial.preview.shutter})
    trial.preview.after_ns = time.monotonic_ns() + (1_000_000_000 if capture is None else 0)
    state.flat_capture = trial
    if capture is None:
        _show_preview_shutter(confirm=bool(state.exposure_notice_until))


def _preview_frame(request):
    global raw_preview
    preview = raw_preview
    if current_screen or sleep_mode or request.config.get("use_case") == "still":
        return
    if preview is None:
        if not state.scanning:
            display.capture(request)
        return
    capture = state.flat_capture
    if capture is not None:
        preview = capture.preview
    check_flat = (capture is not None and capture.dng is None and not capture.failed
                  and capture.next_shutter is None)
    try:
        if preview.metering or check_flat:
            scan_dng.check_raw_config(request.config, _raw_size())
        reading = preview.draw(request, MappedArray, show_histogram=not state.scanning,
                               embed_histogram=state.wide_output is None, capture=display.capture,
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


def _new_preview(shutter, *, metering=False):
    preview = RawPreview(shutter, metering=metering)
    previous = raw_preview
    if previous is not None:
        preview.previous = previous.current_histogram()
    return preview


def _apply_exposure():
    global raw_preview
    if no_camera:
        raw_preview = None
        return
    camera.set_controls(_exposure_controls())
    if preview_zoom == 1 and shutter_speed is not None:
        preview = raw_preview
        if preview is None or preview.metering:
            raw_preview = _new_preview(shutter_speed)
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
            if attempt + 1 < max_retries:
                sleep(retry_delay)
                retry_delay *= 2  # exponential backoff
    logging.error("Failed to communicate with Arduino after several attempts.")
    return False


def _read_transport_status(*, attempts=3, quiet=False) -> Optional[TransportStatus]:
    reg = Command.TRANSPORT_STATUS.value
    for _ in range(attempts):
        try:
            data = arduino.read_i2c_block_data(arduino_i2c_address, reg, protocol.TRANSPORT_STATUS_SIZE)
            status = protocol.decode_transport_status(data)
            if status is not None:
                return status
        except OSError:
            pass
    if not quiet:
        logging.error("No valid controller status")
    return None


def _transport_write(command, token, extra=b""):
    data = protocol.encode_transport(command, token, extra)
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


def _panel_page():
    if not menu_mode:
        return Page.IDLE
    setting = active_setting.page if active_setting else None
    for active, page in ((update_mode, Page.UPDATE), (pairing_mode, Page.PAIRING), (state.ssh, Page.SSH),
                         (setting == "awb", Page.AWB), (target_mode, Page.TARGET),
                         (wifi_mode, Page.WIFI), (logs_mode, Page.LOGS),
                         (unpair_mode, Page.UNPAIR), (setting == "locale", Page.LOCALE),
                         (setting == "filmend", Page.FILMEND), (remote_panel is not None, Page.REMOTE)):
        if active:
            return page
    return state.menu_group


def _read_panel_status() -> Optional[PanelStatus]:
    reg = Command.PANEL_STATUS.value
    try:
        data = arduino.read_i2c_block_data(arduino_i2c_address, reg, protocol.PANEL_STATUS_SIZE)
    except OSError:
        return None
    panel = protocol.decode_panel_status(data, len(MENU_GROUPS[Page.MAIN]))
    if panel and panel.page in MENU_GROUPS and panel.row >= len(MENU_GROUPS[panel.page]):
        return None
    return panel


def _panel_command():
    display.controls.suspend()
    panel = _read_panel_status()
    if not panel:
        return None
    if state.panel and state.panel.session != panel.session:
        state.needs_setup = True
        return None
    if state.setup_request:
        # Either the request or the single-use reply went missing.
        tell_arduino(state.setup_request)
        return None
    if not panel.event or panel == state.panel:
        return None  # Retry the acknowledgement without repeating the action.
    state.panel = panel
    if panel.event == Command.NEEDS_SETUP.value:
        state.needs_setup = True
        return None
    if panel.event in (Command.MENU_NEXT.value, Command.MENU_PREV.value, Command.MENU_SELECT.value):
        if panel.page not in MENU_GROUPS or not menu_mode:
            state.needs_setup = True
            return None
        _show_group(Page(panel.page), panel.row)
        return None
    return protocol.panel_reply(panel)


def _ack_panel():
    panel = state.panel
    if not panel or state.needs_setup or state.scanning or sleep_mode or shutting_down:
        return
    page = _panel_page()
    if state.setup_request or state.overlay_retry or not overlay_supported or no_camera or mcu_flash_in_progress:
        return
    if panel.event == Command.CALIB_MOTOR_START.value:
        return  # The controller will send its result after braking.
    if panel.event or page != panel.page:
        display.controls.suspended = True
        row = menu_selected if menu_mode else 0
        if state.displayed_panel != (page, row):
            return
        # The same write is safe after either kind of bus failure. Read
        # back the new revision even when the OS reported a write error.
        _transport_write(Command.PANEL_ACK, panel.session, struct.pack("<HBB", panel.revision, page, row))
        result = _read_panel_status()
        if (not result or result.session != panel.session or result.event or
                result.revision != ((panel.revision + 1) & 0xffff) or (result.page, result.row) != (page, row)):
            return
        state.panel = result
        display.controls.suspended = page in (Page.REMOTE, Page.PAIRING, Page.WIFI, Page.SSH)


def _legacy_exit(command):
    if state.panel is None and not tell_arduino(command):
        state.needs_setup = True


def _configure_controller():
    state.needs_setup = True
    display.controls.ready = False
    display.controls.reset()
    if globals().get("arduino") is None or globals().get("arduino_i2c_address") is None:
        show_screen("controller-error")
        return
    if state.wake_deadline is not None and time.monotonic() < state.wake_deadline:
        status = _read_transport_status(attempts=1, quiet=True)
        if not status:
            return
    else:
        status = _read_transport_status()
    state.wake_deadline = None
    duty = _load_motor_calib()
    mode = FILMEND_OPTIONS[filmend_stored_idx][1]
    if status and (status.scanning or status.stopping):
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
        panel = _read_panel_status()
        if not panel or panel.session != token or panel.event != Command.NEEDS_SETUP.value:
            logging.error("Controller did not confirm the panel protocol")
            continue
        _transport_write(Command.ARM, token)
        status = _read_transport_status()
        if status and status.armed and (status.token, status.duty, status.mode) == (token, duty, mode):
            state.needs_setup = False
            state.panel = panel
            state.setup_request = Command.TELL_INITVALUES
            display.controls.suspended = True
            if target_mode and target_validation_error:
                _show_target_validation_error()
            if current_screen == "controller-error":
                show_ready_to_scan()
            tell_arduino(Command.TELL_INITVALUES)
            return
    logging.error("Cannot verify controller settings")
    show_screen("controller-error")


def ask_arduino() -> Optional["list[int]"]:
    global arduino
    # Check if arduino is initialized
    if 'arduino' not in globals() or arduino is None:
        return None
    # Keep total retry block reasonable so we don't starve the camera pipeline.
    # V4L2 dequeue timer is 1 s; blocking longer can cause "Camera frontend has timed out".
    max_retries = 6
    retry_delay = 0.01 if state.scanning else 0.07
    for attempt in range(max_retries):
        try:
            response = arduino.read_i2c_block_data(arduino_i2c_address, 0, protocol.POLL_SIZE)
            reply = protocol.decode_poll(response)
            if reply is not None:
                return reply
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


_backup_incomplete = False
_backup_retry_at = 0.0


def _eeprom_backup_all():
    global _backup_incomplete, _backup_retry_at
    restoring = settings_backup.restore_pending
    result = settings_backup.sync(arduino)
    if (restoring and not settings_backup.restore_pending and globals().get("state")
            and state.preferences_loaded):
        _apply_preferences()
        state.needs_setup = True
        state.reset_gate()
        state.target_failed = True
        state.target_probe = None
    _backup_incomplete = not result
    # Retrying cannot make a smaller EEPROM hold more network history.
    _backup_retry_at = time.monotonic() + 60 if result is None else 0
    return not _backup_incomplete


def _request_shutdown(_signum=None, _frame=None):
    global shutting_down, shutdown_requested_at
    shutting_down = True
    shutdown_requested_at = time.monotonic()

def _force_exit(status):
    logging.error("Shutdown timed out")
    os._exit(status)

def _start_shutdown_timer(timeout_s: float = 5.0):
    global shutdown_timer
    if shutdown_timer is not None:
        return
    status = 1 if sys.exc_info()[0] else 0
    shutdown_timer = threading.Timer(timeout_s, _force_exit, args=(status,))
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
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    warning = None
    for line in result.stdout.splitlines():
        lower = line.lower()
        if "over-current" in lower or "insufficient power" in lower:
            return line.strip()
        if "undervoltage" in lower or "under-voltage" in lower:
            warning = line.strip()
        elif warning and ("voltage normalised" in lower or "voltage normalized" in lower):
            warning = ""
    return warning


def _check_usb_power_warning(*, after_wake=False) -> None:
    global last_usb_power_check, usb_power_warning_logged, power_warning_active
    now = time.monotonic()
    if not after_wake and now - last_usb_power_check < USB_POWER_CHECK_INTERVAL_S:
        return
    last_usb_power_check = now
    warning_line = _dmesg_power_warning()
    # Only an explicit recovery after the last undervoltage clears the
    # latch on wake. Missing logs and over-current are inconclusive.
    if after_wake and warning_line == "":
        power_warning_active = usb_power_warning_logged = False
    if warning_line:
        if not usb_power_warning_logged:
            logging.warning("Detected USB power warning in dmesg: %s", warning_line)
        usb_power_warning_logged = power_warning_active = True
    if power_warning_active and not sleep_mode:
        if state.scanning:
            state.stop_scan()
        if current_screen != "too-much-power":
            show_screen("too-much-power")

def _clear_usb_speed_warning():
    global usb3_warning_active, usb_speed_warning_logged, last_usb_speed_check
    usb3_warning_active = usb_speed_warning_logged = False
    last_usb_speed_check = 0.0


def _check_usb3_speed_warning() -> None:
    global last_usb_speed_check, usb_speed_warning_logged, usb3_warning_active
    now = time.monotonic()
    if storage_location != 1 or not os.path.ismount("/mnt/usb"):
        _clear_usb_speed_warning()
        return
    if now - last_usb_speed_check < USB3_CHECK_INTERVAL_S:
        return
    last_usb_speed_check = now
    mount_device = _get_mount_device("/mnt/usb")
    block_device = _get_block_device_name(mount_device) if mount_device else None
    speed = _find_usb_speed(block_device) if block_device else None
    if speed is None or speed >= 1000.0:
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

def _ensure_controller_firmware():
    global mcu_flash_in_progress
    # Retire the old on-card cache. A replacement board can have different firmware.
    Path(MCU_HEX_HASH_FILE).unlink(missing_ok=True)
    command = ["bash", MCU_FLASH_SCRIPT, "--startup"]
    mcu_flash_in_progress = True
    try:
        result = subprocess.run([*command, "--check"])
        if result.returncode == 3:  # A complete read found different firmware.
            show_screen("updating-ino")
            subprocess.run(command, check=True)
        else:
            result.check_returncode()
        sleep(2)  # The programmer resets the controller even on a read.
        for attempt in range(3):
            if attempt:
                sleep(.1)
            if _read_transport_status() is not None and _read_panel_status() is not None:
                return
        raise RuntimeError("The controller did not confirm the transport and panel protocols")
    finally:
        mcu_flash_in_progress = False


def _notify_ready():
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.sendto(b"READY=1", address)
    os.environ.pop("NOTIFY_SOCKET")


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
    disk = _find_usb_disk_name()
    if not disk or not disk.strip():
        logging.info("USB mount: no removable/USB disk found")
        return False
    disk = disk.strip()
    if not disk.startswith(("sd", "mmcblk", "nvme")):
        logging.info("USB mount: unsupported disk name '%s'", disk)
        return False
    try:
        if USB_FAILED.read_text().strip() == disk:
            return False
    except FileNotFoundError:
        pass
    if USB_CHECKING.exists():
        return False
    logging.info("USB mount: attempting %s", disk)
    result = subprocess.run(
        ["sudo", "/usr/local/sbin/mount-largest-usb.sh", disk], timeout=30 * 60,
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
    return manage.is_paired()


def _find_usb_disk_name() -> Optional[str]:
    result = subprocess.run(
        ["lsblk", "-nr", "-o", "NAME,TYPE,RM,TRAN"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False, timeout=3,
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


def switch_lsyncd_config(route: int) -> TargetOutcome:
    global ready_to_scan
    with _target_lock:
        if state.scanning or sleep_mode or shutting_down or state.transfer.busy(RAW_DIRS_PATH):
            return TargetOutcome.BUSY
        outcome = _switch_lsyncd_config(route)
    if outcome is TargetOutcome.FAILED:
        ready_to_scan = False
        state.host_error_screen = None if route else "storage-error"
        show_screen("storage-error")
    elif outcome is TargetOutcome.ACTIVE:
        if not shutting_down and not _menu_active():
            if state.gate_empty:
                ready_to_scan = False
                show_screen("insert-film")
            else:
                show_ready_to_scan()
        if route:
            # The USB helper pins the mount by descriptor during the copy.
            _refresh_usb_resources(_is_paired(), force=True)
        else:
            threading.Thread(target=sync_host_resources, args=(_read_user_and_host(), _read_scan_destination()),
                             daemon=True).start()
    return outcome


def _switch_lsyncd_config(route):
    global storage_location, ethernet_sync_ready
    state.requested_target = route
    storage_location = None
    ethernet_sync_ready = False
    _clear_usb_speed_warning()
    state.target_failed = True
    target_conf = LSYNCD_CONF_LOCAL if route else LSYNCD_CONF_NET
    if (route and not _usb_checked()) or (not route and not _is_paired()):
        return _await_target(route)
    try:
        _atomic_symlink(target_conf, LSYNCD_ACTIVE_CONF)
        subprocess.run(["sudo", "systemctl", "restart", "filmkorn-lsyncd.service"],
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        logging.exception("Cannot switch scan target")
        return TargetOutcome.FAILED
    # The physical switch or media may have changed during the restart.
    if shutting_down or sleep_mode:
        return TargetOutcome.BUSY
    selected = _selected_route()
    if selected != route or (route and not _usb_checked()) or (not route and not _is_paired()):
        return _await_target(selected)
    storage_location = route
    state.target_failed = False
    state.host_error_screen = None
    ethernet_sync_ready = not route
    state.recheck_mac_at = time.monotonic() + 10
    return TargetOutcome.ACTIVE


def check_available_disk_space():
    """Hold READY while the RAM disk drains. Keep polling STOP in the main loop."""
    now = time.monotonic()
    wait = state.roll.disk_wait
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
            state.roll.last_progress = now
            state.roll.disk_wait = None
            clear_overlay()
        return True
    if not wait:
        state.roll.disk_wait = DiskWait(now)
        show_screen("waiting-for-files-to-sync")
        return False
    wait.next_check = now + 0.5
    return False


def _recover_transfer():
    global storage_location, ethernet_sync_ready
    state.transfer.begin_recovery()
    active = os.path.realpath(LSYNCD_ACTIVE_CONF)
    if active not in (LSYNCD_CONF_LOCAL, LSYNCD_CONF_NET):
        logging.error("Cannot identify the target for pending frames")
        show_screen("storage-error")
        state.target_failed = True
        return
    storage_location = int(active == LSYNCD_CONF_LOCAL)
    # Keep the original route until the worker has drained the queue.
    ethernet_sync_ready = active == LSYNCD_CONF_NET
    try:
        subprocess.run(["sudo", "systemctl", "restart", "filmkorn-lsyncd.service"],
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        state.target_failed = True
        logging.exception("Could not restart file transfer")


# Camera Features
def set_init_values(arg_bytes):
    if (arg_bytes[1] << 8 | arg_bytes[0]) > 1023:
        return
    if state.setup_request == Command.TELL_INITVALUES:
        state.setup_request = None
    if _load_board_rev() is None or (display.controls.enabled and not display.controls.ready):
        if state.panel:
            state.setup_request = Command.TELL_BOARD_REV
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
    flat = False
    empty_gate = None
    if preview_zoom == 1 and not state.calibration:
        flat = state.flat_dng is not None
        if not flat and state.flat_capture is not None:
            empty_gate = _("exposure.empty-gate")
    options = dict(locked=locked, hint=hint, flat=flat, empty_gate=empty_gate)
    overlay = overlays.preview(text, size=preview_size, **options)
    pending_overlay = None
    if shutting_down or sleep_mode or no_camera:
        return
    panel = None
    if not state.scanning:
        panel = overlays.PreviewPanel(text, **options)
    _set_overlay(overlay, panel)


def _show_preview(zoom):
    if no_camera:
        return
    global preview_zoom
    if state.usb_notice_until:
        state.usb_notice_until = 0
    state.exposure_notice_until = 0
    camera_start()
    preview_zoom = zoom
    state.preview_idle_since = None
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


def save_scan_dng(request, path):
    measure = None
    if filmend_stored_idx == FILMEND_CONTENTS_IDX and state.roll.check_film_contents():
        measure = gate_clipped
    data, empty_gate = scan_dng.encode_and_measure(request, _raw_size(), measure)
    scan_dng.write(path, data)
    return empty_gate


def _camera_offline():
    global no_camera, camera, camera_running, preview_started, overlay_ready, current_screen, idle_since
    global preview_zoom, raw_preview
    no_camera = True
    display.controls.ready = False
    display.controls.reset()
    current_screen = "no-camera-connected"
    idle_since = time.monotonic()
    preview_zoom, raw_preview = 0, None
    state.calibration = None
    state.reset_gate()
    state.needs_setup = True
    state.displayed_panel = state.overlay_retry = None
    state.wide_output = state.preview_panel = state.preview_fallback = None
    if camera is not None:
        for action in (camera.stop_preview, camera.stop, camera.close):
            try:
                action()
            except Exception:
                logging.debug("Camera already stopped", exc_info=True)
    camera_running = preview_started = overlay_ready = False
    camera = None
    display.screen(mode="No camera connected")
    _show_tty_warning("No Camera Connected")


def _check_download(download):
    if download and (download.done.is_set() or shutting_down or time.monotonic() >= download.created + 14):
        _send_remote_button(stop_only=True)
        raise TimeoutError("Preview request cancelled")


def _auto_jpeg(download=None):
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
        camera.switch_mode(still, wait=False).get_result(timeout=2.5)
        deadline = time.monotonic() + 8
        for i in range(20):
            _check_download(download)
            request = _capture_before(deadline, download)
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
        try:
            camera.switch_mode(preview, wait=False).get_result(timeout=2.5)
            _apply_camera_controls()
            _apply_zoom()
        except Exception:
            _camera_offline()
            raise
    with io.BytesIO() as output:
        image.save(output, "JPEG", quality=95, subsampling=0)
        return output.getvalue()


def _download_frame(kind, download=None):
    global preview_zoom
    _check_download(download)
    _cancel_flat()
    if kind == "jpg":
        return _auto_jpeg(download)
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
        minimum_us = _minimum_exposure()
        after_ns = time.monotonic_ns()
        deadline = time.monotonic() + 4.5
        for index in range(12):
            _check_download(download)
            request = _capture_before(deadline, download)
            try:
                meta = request.get_metadata()
                if (request.config["raw"]["size"] != size
                        or settled_exposure(meta, size, shutter_speed, after_ns,
                                            queued=index < CAMERA_BUFFERS, minimum_us=minimum_us) is None):
                    continue
                return scan_dng.encode(request, size)
            finally:
                request.release()
        raise RuntimeError(f"No settled download at {shutter_speed} µs, last metadata {meta}")
    finally:
        preview_zoom = original_zoom
        try:
            if size != original_size:
                _reconfigure_camera(original_size, temporary=True)
            elif original_zoom != 1:
                _apply_zoom()
        except Exception:
            _camera_offline()
            raise


def _poll_download(idle):
    job = display.controls.pending_frame(display.context)
    if job is None:
        return
    data = None
    try:
        if (idle and preview_zoom and not current_screen and not sleep_mode and not shutting_down
                and camera_running and shutter_speed and not state.scanning and not state.calibration):
            data = _download_frame(job.kind, job)
    except Exception:
        logging.exception("Could not capture a preview frame")
    finally:
        display.controls.finish_frame(job, data)


def _release_late_request(job):
    try:
        job.get_result().release()
    except Exception:
        logging.exception("Camera request failed after timeout")


def _capture_before(deadline, download=None):
    # A disconnected camera can leave the first job pending indefinitely.
    # Repeated Start presses must not queue more jobs behind it.
    if state.late_request is not None and state.late_request.is_alive():
        raise TimeoutError("Still waiting for the previous camera request")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Camera deadline expired")
    job = camera.capture_request(wait=False)
    try:
        while True:
            _check_download(download)
            try:
                request = job.get_result(timeout=min(remaining, .1) if download else remaining)
                break
            except TimeoutError:
                remaining = deadline - time.monotonic()
                if not download or remaining <= 0:
                    raise
    except TimeoutError:
        # The camera may still complete the queued job. Return its buffer once.
        state.late_request = threading.Thread(target=_release_late_request, args=(job,), daemon=True)
        state.late_request.start()
        raise
    if time.monotonic() >= deadline or (download and download.done.is_set()):
        request.release()
        raise TimeoutError("Late camera request")
    return request


def _capture_settled(stop_ns):
    deadline = time.monotonic() + 4.5
    # Picamera2 uses SensorTimestamp minus ExposureTime for the first row.
    # A queued image can arrive late enough to pass a wall-clock delay.
    cutoff_ns = stop_ns + FILM_SETTLE_NS
    minimum = 1 if current_resolution_switch == 0 else 0
    roll = state.roll
    if roll.warmup_needed:
        minimum = 5
    for _ in range(minimum):
        _capture_before(deadline).release()

    # Stop on persistent camera or clock errors instead of advancing with a suspect frame.
    minimum_us = _minimum_exposure()
    for _ in range(12):
        candidate = _capture_before(deadline)
        accepted = False
        try:
            meta = candidate.get_metadata()
            exposure = settled_exposure(meta, _raw_size(), shutter_speed, cutoff_ns, minimum_us=minimum_us)
            if exposure is not None and roll.exposure in (None, exposure):
                roll.exposure = exposure
                roll.warmup_needed = False
                accepted = True
                return candidate
        finally:
            if not accepted:
                candidate.release()
    raise RuntimeError(f"No settled exposure at {shutter_speed} µs "
                       f"(roll={roll.exposure}, cutoff={cutoff_ns}, last metadata {meta})")


def shoot_raw(arg_bytes):
    sequence = int.from_bytes(arg_bytes[:2], "little")
    if not state.scanning:
        status = _read_transport_status()
        if not status or not status.shooting or sequence != status.sequence:
            return
        logging.error("Declining a pending shot without a confirmed roll. Press Start for a new roll.")
        _end_transport(Command.ABORT_SCAN, status.token)
        show_screen("transport-error")
        return
    roll = state.roll
    if sequence != roll.sequence:
        if sequence == ((roll.sequence - 1) & 0xffff):
            logging.debug("Repeated SHOOT %d, frame %d already saved", sequence, roll.next_frame - 1)
            say_ready()
        else:
            logging.warning("Ignoring shot %d, expected %d", sequence, roll.sequence)
        return
    if no_camera or shutter_speed is None or shutting_down or power_warning_active:
        state.stop_scan()
        return
    stop_ns = time.monotonic_ns()
    request = None
    try:
        if roll.path_pattern is None or not os.path.isdir(os.path.dirname(roll.path_pattern)):
            raise OSError("RAWs path inaccessible")
        camera_start()
        camera.set_controls(_exposure_controls())
        request = _capture_settled(stop_ns)
        status = _read_transport_status()
        if (not status or not status.armed or not status.lit or status.fault
                or status.token != roll.token or status.sequence != sequence
                or not (status.shooting or status.stopping)):
            logging.error("Cannot confirm illumination for frame %d", roll.next_frame)
            state.stop_scan()
            show_screen("transport-error")
            return
        empty_gate = save_scan_dng(request, roll.path_pattern.format(roll.next_frame))
        display.capture(request)
    except Exception:
        logging.exception("Could not capture or save frame %d", roll.next_frame)
        state.stop_scan()
        show_screen("dng-error")
        return
    finally:
        if request is not None:
            request.release()
    film_ended = roll.frame_saved(empty_gate=empty_gate)
    display.advances += 1
    now = time.time()
    if roll.last_frame_time is not None:
        elapsed_time = now - roll.last_frame_time
        avg_fps = roll.average_fps(elapsed_time)
        logging.info(
            "One raw with shutter speed %s taken in %.2fs, avg %.1ffps (count %d)",
            _format_shutter_speed(shutter_speed),
            elapsed_time,
            avg_fps,
            roll.fps_count,
        )
        update_fps_overlay(avg_fps)
    else:
        logging.info(
            "One raw with shutter speed %s taken (first frame, fps not yet measured)",
            _format_shutter_speed(shutter_speed),
        )
    roll.last_frame_time = now
    if status.stopping:
        state.stop_scan(arg_bytes)
    elif film_ended:
        logging.info("Blank frame detection stopped the scan after %d empty frames through frame %d",
                     roll.empty_frames, roll.next_frame - 1)
        state.stop_scan()
    else:
        say_ready()

def _trial_exposure(shutter):
    global raw_preview
    # Keep the committed shutter separate. Only the preview sees trial values.
    camera.set_controls({**_exposure_controls(), "ExposureTime": shutter})
    raw_preview = _new_preview(shutter, metering=True)
    _show_preview_badge(_format_shutter_speed(shutter), hint=_("exposure.measuring"))


def _end_calibration(*, failed=False):
    state.calibration = None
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
    set_exposure(arg_bytes)


def toggle_exposure(arg_bytes):
    if (state.scanning or no_camera or preview_zoom != 1 or current_screen
            or shutter_speed is None or arg_bytes[1] > 3):
        return
    if state.locked_pot is not None or state.calibration:
        _return_to_manual(arg_bytes)
        return
    state.exposure_notice_until = 0
    state.calibration = _exposure_meter()
    _trial_exposure(state.calibration.trial_shutter(shutter_speed))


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
    if state.scanning and button in monitor.STOP_CODES:
        button = monitor.BUTTONS["stop"]
        state.roll.stop_requested = True
    if stop_only and state.roll.stop_requested:
        button = monitor.BUTTONS["stop"]
    if button is None or sleep_mode or shutting_down or mcu_flash_in_progress or state.needs_setup:
        return False
    # A failed write may have arrived. Only Stop is safe to repeat here.
    # Scans already retry Stop before sending the next READY.
    attempts = 2 if button == monitor.BUTTONS["stop"] and not state.scanning else 1
    for _ in range(attempts):
        try:
            arduino.write_i2c_block_data(arduino_i2c_address, Command.REMOTE_BUTTON.value,
                                         [button, button ^ 0xff])
            break
        except OSError as exc:
            logging.warning("Remote button write failed: %s", exc)
    else:
        return False
    # The controller reports the same motion flag for a step and continuous winding.
    step = button in (monitor.BUTTONS["back"], monitor.BUTTONS["step"])
    state.remote_step_until = time.monotonic() + 0.6 if step else 0
    return True


def say_ready():
    if shutting_down or power_warning_active or state.needs_setup:
        if state.scanning:
            state.stop_scan()
        return False
    if _send_remote_button(stop_only=True) or state.roll.stop_requested:
        return False
    if not state.scanning or not check_available_disk_space():
        return False
    if state.flat_dng is not None:
        try:
            scan_dng.write(state.roll.path_pattern.format(0), state.flat_dng)
        except OSError:
            logging.exception("Could not save the empty gate. Continuing with frame 1.")
        state.flat_dng = None
        if not check_available_disk_space():
            return False
    if shutting_down or power_warning_active or state.needs_setup:
        state.stop_scan()
        return False
    # A conflict or Stop can arrive while we write frame zero or resume after a pause.
    if _check_roll_conflict() or _send_remote_button(stop_only=True) or state.roll.stop_requested:
        return False
    return _transport_write(Command.READY_FRAME, state.roll.token, struct.pack("<H", state.roll.sequence))


def _apply_preferences():
    global awb_stored_idx, filmend_stored_idx, target_stored_idx
    _load_locale(_load_locale_setting())
    overlay_cache.clear()
    awb_stored_idx = _load_awb_setting()
    filmend_stored_idx = _load_filmend_setting()
    target_stored_idx = _load_target_setting()


def setup():
    _claim_instance()
    progress = update_progress.Progress() if update_progress.during_restart() else None
    try:
        if progress:
            progress.show("startup")
        _setup_hardware(progress)
    finally:
        if progress:
            progress.stop()


def _setup_hardware(progress):
    global arduino, state, camera, preview_size, overlay_ready, overlay_supported, overlay_retry_count
    global current_resolution_switch, last_resolution_label, last_sleep_button_state
    global last_sleep_button_change, sleep_button_armed, dmesg_since, current_version_label
    global GPIO, SMBus, MappedArray, PanelPreview, Transform, controls
    import RPi.GPIO as GPIO
    from smbus2 import SMBus
    from picamera2 import MappedArray, Picamera2
    from hdmi_preview import PanelPreview
    from libcamera import Transform, controls

    # During driver imports SIGTERM must still terminate before hardware startup.
    signal.signal(signal.SIGTERM, _request_shutdown)
    os.chdir("/home/pi/Filmkorn-Raw-Scanner/raspi")
    
    atexit.register(cleanup_terminal)
    if not progress:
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
    start_time = datetime.now()
    dmesg_since = start_time.strftime('%Y-%m-%d %H:%M:%S')
    logging.info("Scanner started at %s", start_time.strftime('%Y-%m-%d %H:%M:%S'))
    current_version_label = releases.version_label(repo_root)
    if current_version_label:
        logging.info("Version: %s", current_version_label)
    pairing_screen = not progress and _show_pairing_restart()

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
    
    state = State()
    state.system_check = system_update.HOLD.exists()
    # Restore settings before choosing a storage route or building overlays.
    arduino = SMBus(1) # Indicates /dev/ic2-1 where the Arduino is connected
    sleep(1) # wait a bit here to avoid i2c IO Errors

    # The first EEPROM read needs checked replies, including on an upgrade.
    _ensure_controller_firmware()
    if (manage.SSH / "filmkorn_reset").exists():
        _reset_settings()
    state.notices.load(current_version_label)
    if not manage.reconcile():
        logging.warning("No verified host pairing. Network scans are disabled.")

    # Restore any dotfiles missing from the filesystem from EEPROM backup,
    # then sync all currently present dotfiles back to EEPROM.
    _eeprom_backup_all()
    _apply_preferences()
    state.preferences_loaded = True
    time.sleep(0.1)

    state.requested_target = _selected_route()
    logging.info("Requested scan target (1=USB, 0=Ethernet): %s", state.requested_target)

    # GPIO 26 (BCM) input. Sleep/wake button (momentary, active low).
    GPIO.setup(26, GPIO.IN, pull_up_down=GPIO.PUD_OFF)
    last_sleep_button_state = GPIO.input(26)
    last_sleep_button_change = time.monotonic()
    sleep_button_armed = (last_sleep_button_state == 1)


    dng_packing.enable()
    _refresh_display_name()
    monitor.start(display)
    global no_camera
    camera = None
    detected = False
    try:
        detected = bool(Picamera2.global_camera_info())
        if not detected:
            raise RuntimeError("No camera detected")
        # Use scientific tuning file - no lens shading correction, better for telecine
        # See: https://forums.kinograph.cc/t/pi-hq-camera-vs-dslr-image-fidelity/2810/32
        tuning = Picamera2.load_tuning_file('imx477_scientific.json')
        camera = Picamera2(tuning=tuning)
        camera.pre_callback = _preview_frame
        overlay_ready = False
        overlay_supported = True
        overlay_retry_count = 0
        raw_size = _raw_size()
        camera_config = _create_camera_config(raw_size)
        camera.configure(camera_config)
        scan_dng.check_raw_config(camera.camera_configuration(), raw_size)

        preview_size = camera.camera_configuration().get("main", {}).get("size", preview_size)
        _apply_camera_controls()
        if progress:
            progress.stop()
        if pairing_screen or progress:
            clear_tty1()
        camera_start()
        overlay_ready = True
        _apply_overlay_if_ready()
    except Exception as exc:
        if progress:
            progress.stop()
        logging.error("Camera initialization failed: %s", exc)
        _camera_offline()
        if progress and detected:
            # A detected sensor that cannot produce our RAW format must
            # fail the updater's startup check before it commits the change.
            raise

    # A service restart can leave an earlier roll waiting in the same RAM disk.
    if has_pending_files(RAW_DIRS_PATH):
        _recover_transfer()
    else:
        state.target_failed = True
        _poll_target(time.monotonic())

    if state.requested_target != 1:
        _refresh_usb_resources(_is_paired())
    # Seed pairing file mtimes so the first loop() check doesn't trigger a spurious backup
    for path in EEPROM_WATCH_FILES:
        try:
            _eeprom_pairing_mtimes[path] = os.path.getmtime(path) if os.path.isfile(path) else 0.0
        except OSError:
            _eeprom_pairing_mtimes[path] = 0.0

    # Show a first screen to indicate we are running.
    # Only require host pairing when the active target is the host computer (storage_location == 0).
    # USB and GPIO5-pointing-to-USB targets don't need a paired host to be ready.
    if state.transfer.draining:
        show_screen("waiting-for-files-to-sync")
    elif state.requested_target != 0 or _is_paired():
        show_ready_to_scan()
    else:
        show_screen(_unpaired_screen())
    # The first main-loop iteration verifies configuration after CLI recovery options.
    state.needs_setup = True


def _refresh_display_name():
    try:
        name = manage.display_name()
    except (OSError, ValueError):
        name = ""
    if not name or name == "Unnamed Scanner":
        name = "Filmkorn"
    if display.name != name:
        display.name = name
        refresh = current_screen in overlay_cache and current_screen in overlays.SCREEN_DEFINITIONS
        overlay_cache.clear()
        if refresh:
            # Shutter changes reuse the cached slide, including its scanner name.
            show_screen(current_screen)


def _check_pairing_file_mtimes() -> None:
    """Detect externally-written pairing files and trigger EEPROM backup when they change."""
    global _eeprom_pairing_mtimes, _eeprom_last_mtime_check
    if state.scanning or state.transfer.draining or _menu_active():
        return
    now = time.monotonic()
    if now - _eeprom_last_mtime_check < EEPROM_PAIRING_MTIME_INTERVAL:
        return
    _eeprom_last_mtime_check = now
    changed = False
    for path in EEPROM_WATCH_FILES:
        try:
            mtime = os.path.getmtime(path) if os.path.isfile(path) else 0.0
        except OSError:
            mtime = 0.0
        if _eeprom_pairing_mtimes.get(path) != mtime:
            _eeprom_pairing_mtimes[path] = mtime
            changed = True
    label_path = manage.SSH / manage.LABEL
    try:
        label_mtime = label_path.stat().st_mtime_ns
    except OSError:
        label_mtime = None
    if changed or label_mtime != display.label_mtime:
        display.label_mtime = label_mtime
        _refresh_display_name()
    if changed or (_backup_retry_at and now >= _backup_retry_at):
        _eeprom_backup_all()


def loop():
    _poll_overlay()
    _poll_controller()
    _ack_panel()
    if pairing_requests is not None and not state.system_check:
        _poll_pairing_request(time.monotonic())
    if (not state.startup_confirmed and not state.needs_setup and not shutting_down
            and state.panel and state.setup_request is None and (no_camera or not state.panel.event)):
        if state.system_check:
            if no_camera or not camera.capture_metadata():
                raise RuntimeError("System update requires a working camera")
            if not _transport_stopped():
                raise RuntimeError("Cannot confirm idle transport")
        _notify_ready()
        state.startup_confirmed = True


def _poll_controller():
    global idle_since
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
    if not state.system_check:
        _poll_access(time.monotonic())
        _check_pairing_file_mtimes()
    if state.needs_setup:
        return

    received = ask_arduino()  # This tells us what to do next. See Command enum.
    if state.exposure_notice_until and time.monotonic() >= state.exposure_notice_until:
        state.exposure_notice_until = 0
        if preview_zoom == 1 and current_screen is None and not state.scanning:
            _show_preview_shutter()
    if state.calibration and (time.monotonic() >= state.calibration.deadline or raw_preview is None):
        logging.warning("No usable preview for exposure calibration")
        _end_calibration(failed=True)

    # A reset or STOP takes precedence over timeouts, dialogs and preview work.
    if received is not None and received[0] == Command.NEEDS_SETUP.value:
        if state.scanning:
            state.stop_scan()
            show_screen("transport-error")
        _discard_flat()
        state.reset_gate()
        _reset_panel()
        _configure_controller()
        return
    if received is not None and received[0] == Command.STOP_SCAN.value:
        state.stop_scan(received[1:])
        return
    if state.scanning and _stop_stalled_scan(state.roll):
        return
    if received is None:
        _cancel_flat()
        return
    if received[0] == Command.PANEL_EVENT.value:
        _cancel_flat()
        received = _panel_command()
        if received is None:
            return

    if received[0] != Command.IDLE.value:
        logging.debug(f"ask_arduino raw: {received}")
        state.roll.idle_since = None
    elif state.scanning:
        _retry_idle_scan(state.roll)

    try:
        command = Command(received[0])
    except ValueError:
        _cancel_flat()
        logging.error(f"Received unknown command byte: {received[0]} (raw: {received})")
        return

    if state.system_check and command not in (Command.SET_INITVALUES, Command.BOARD_REV):
        return
    if not state.scanning:
        _poll_download(command == Command.IDLE and received[3] != 2)
    if not state.scanning and command in (Command.IDLE, Command.SET_EXP) and received[3] == 2:
        idle_since = None
        state.preview_idle_since = None
        if state.notice_text:
            state.notice_text = ""
            if current_screen in NOTICE_SCREENS:
                _render_scan_overlay()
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
            if not state.scanning and state.notices.installed:
                _poll_update_notice()
        return
    if command == Command.START_SCAN:
        state.start_scan(received[1:])
    elif command == Command.SET_INITVALUES:
        set_init_values(received[1:])
    elif command == Command.BOARD_REV:
        _board_revision(received)
    elif not _dispatch_settings(command, received):
        _dispatch_camera(command, received)


def _stop_stalled_scan(roll):
    if roll.disk_wait:
        if time.monotonic() - roll.disk_wait.started >= 60:
            state.stop_scan()
            logging.error("Storage pause exceeded one minute")
            show_screen("storage-error")
            return True
    elif roll.last_progress is not None:
        if time.monotonic() - roll.last_progress >= 15:
            logging.error("No scan progress for 15 seconds")
            state.stop_scan()
            show_screen("transport-error")
            return True
    return False


def _retry_idle_scan(roll):
    # Watchdog: if we keep getting IDLE during an active scan, the Arduino
    # may have missed our READY.  Re-send it after SCAN_IDLE_TIMEOUT.
    now = time.monotonic()
    if roll.idle_since is None:
        roll.idle_since = now
    elif now - roll.idle_since >= SCAN_IDLE_TIMEOUT:
        logging.warning("Scan idle watchdog: %.1fs of IDLE during active scan — re-sending READY",
                        now - roll.idle_since)
        if say_ready():
            logging.info("Scan idle watchdog: READY re-sent successfully")
        else:
            logging.warning("Scan idle watchdog: failed to re-send READY")
        roll.idle_since = now  # reset to avoid spamming, will retry after another timeout


def _board_revision(received):
    if state.setup_request == Command.TELL_BOARD_REV:
        state.setup_request = None
    signature = Command.REMOTE_BUTTON.value
    display.controls.ready = display.controls.enabled and received[2:4] == [signature, signature ^ 255]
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


def _dispatch_settings(command, received):
    """Return whether the panel consumed this command, including ignored submenu input."""
    global menu_mode
    if command == Command.MENU_ENTER:
        _enter_menu_mode(received[1])
    elif command in (Command.REMOTE_ENTER, Command.REMOTE_PREV, Command.REMOTE_NEXT,
                     Command.REMOTE_CONFIRM, Command.REMOTE_CANCEL):
        _remote_menu(command)
    elif command == Command.LEGACY_LATENCY_ENTER:
        _legacy_exit(Command.LEGACY_LATENCY_EXIT)
    elif command == Command.MENU_EXIT:
        _exit_menu_mode()
    elif command == Command.MENU_PREV:
        _move_menu_selection(-1)
    elif command == Command.MENU_NEXT:
        _move_menu_selection(1)
    elif command == Command.MENU_SELECT:
        pass  # Older sketches follow this with a specific entry command.
    elif command == Command.PAIRING_ENTER:
        logging.info("pairing: received pairing enter command")
        _enter_pairing_mode()
    elif command == Command.PAIRING_CANCEL:
        _cancel_pairing_mode()
    elif command == Command.SSH_ENTER:
        _enter_ssh()
    elif command == Command.SSH_CANCEL:
        _cancel_ssh()
    elif command == Command.LOGS_ENTER:
        _enter_logs_mode()
    elif command == Command.UNPAIR_ENTER:
        _enter_unpair_mode()
    elif unpair_mode:
        if command == Command.UNPAIR_CANCEL:
            _unpair_cancel()
        elif command == Command.UNPAIR_PREV:
            _move_unpair_selection(-1)
        elif command == Command.UNPAIR_NEXT:
            _move_unpair_selection(1)
        elif command == Command.UNPAIR_CONFIRM:
            _unpair_confirm()
    elif command == Command.UPDATE_ENTER:
        _enter_update_mode()
    elif update_mode:
        if command == Command.UPDATE_CANCEL:
            _update_cancel()
        elif not update_dialog.deadline and not update_in_progress:
            if command == Command.UPDATE_PREV:
                _move_update_selection(-1)
            elif command == Command.UPDATE_NEXT:
                _move_update_selection(1)
            elif command == Command.UPDATE_CONFIRM:
                _update_confirm()
    elif active_setting is not None:
        _setting_command(command)
    elif command == Command.AWB_ENTER:
        _enter_awb_mode()
    elif command == Command.LOCALE_ENTER:
        _enter_locale_mode()
    elif command == Command.FILMEND_ENTER:
        _enter_filmend_mode()
    elif command == Command.TARGET_ENTER:
        _enter_target_mode()
    elif target_mode:
        _target_command(command)
    elif command in TARGET_COMMANDS:
        logging.warning("target: received %s but target_mode is False - state mismatch!", command)
    elif command == Command.WIFI_ENTER:
        _enter_wifi_mode()
    elif command in (Command.WIFI_PREV, Command.WIFI_NEXT, Command.WIFI_CONFIRM, Command.WIFI_CANCEL):
        _wifi_command(command)
    elif command == Command.CALIB_MOTOR_START:
        logging.info("motor calib: calibration starting — showing calibrating screen")
        menu_mode = False
        show_screen("calibrating-motor")
    elif command == Command.MOTOR_CALIB_RESULT:
        menu_mode = False
        _motor_calib_result(received)
    else:
        return False
    return True


def _target_command(command):
    global last_target_unknown_command
    if command not in TARGET_COMMANDS:
        if last_target_unknown_command != command:
            logging.warning("target: received unknown command %s (value %d) while in target_mode", command, command.value)
            last_target_unknown_command = command
        return
    last_target_unknown_command = None
    if command == Command.TARGET_PREV:
        _move_target_selection(-1)
    elif command == Command.TARGET_NEXT:
        _move_target_selection(1)
    elif command == Command.TARGET_CONFIRM:
        _target_confirm()
    elif command == Command.TARGET_CANCEL:
        _target_cancel()


def _wifi_command(command):
    logging.info("wifi: received %s, wifi_mode=%s", command, wifi_mode)
    if not wifi_mode:
        logging.warning("wifi: received %s but wifi_mode is False - state mismatch!", command)
        return
    if command == Command.WIFI_PREV:
        _move_wifi_selection(-1)
    elif command == Command.WIFI_NEXT:
        _move_wifi_selection(1)
    elif command == Command.WIFI_CONFIRM:
        _wifi_confirm()
    elif command == Command.WIFI_CANCEL:
        _wifi_cancel()


def _dispatch_camera(command, received):
    action = {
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
    }.get(command)
    if action is None:
        return
    if _menu_active():
        logging.debug("Ignoring %s while in menu/submenu mode", command)
        return
    action(received[1:])


def _poll_idle_sleep(now):
    global idle_since
    if (shutting_down or state.needs_setup or mcu_flash_in_progress
            or _menu_active() or power_warning_active):
        state.preview_idle_since = None
        return
    if not preview_zoom and current_screen not in IDLE_SCREENS:
        return
    # The motion flag fires once, even for a long rewind. Check the motor
    # until it stops and once more before switching off the controller.
    since = state.preview_idle_since if preview_zoom else idle_since
    if since is not None and (
            now - since < SLEEP_TIMEOUT_S or state.transfer.draining or state.target_probe):
        return
    stopped = _transport_stopped()
    if stopped is None:
        return
    if stopped and since is not None:
        _enter_sleep_mode()
    elif preview_zoom:
        state.preview_idle_since = now if stopped else None
    else:
        idle_since = now if stopped else None


class ServiceCycle:
    """Run one pass of the scanner service on the controller thread."""

    def __init__(self):
        self.last_conflict_check = 0.0
        self.last_usb_check = 0.0
        self.last_resolution_check = 0.0

    def step(self, now):
        global idle_since
        if state.system_check and not shutting_down:
            if system_update.HOLD.exists():
                if not state.startup_confirmed:
                    loop()
                time.sleep(0.05)
                return True
            state.system_check = False
        if not state.scanning and not shutting_down:
            if _poll_sleep_button(now):
                time.sleep(0.05)
                return True
            if sleep_mode:
                time.sleep(0.1)
                return True
        if (not state.scanning and not shutting_down and not preview_zoom
                and (current_screen == "no-camera-connected" or pairing_mode)):
            if current_screen == "no-camera-connected" and idle_since is None:
                idle_since = now
            if (
                idle_since is not None
                and (now - idle_since) >= SLEEP_TIMEOUT_S
                and current_screen != "too-much-power"
            ):
                _enter_sleep_mode()
                idle_since = None
                time.sleep(0.1)
                return True
        if not shutting_down and now - self.last_conflict_check >= 1.0:
            self.last_conflict_check = now
            _check_roll_conflict()
            _poll_transfer()
            _poll_target(now)
        if not state.scanning and not shutting_down and now - self.last_usb_check >= 2.0:
            self.last_usb_check = now
            paired = _is_paired()
            _refresh_pairing_requests(paired)
            _refresh_usb_resources(paired)
        loop()
        # Process a step or START queued at the deadline before powering down.
        if not state.scanning and not no_camera:
            _poll_idle_sleep(now)
            if sleep_mode:
                time.sleep(0.1)
                return True
        if update_mode or update_dialog.mailbox is not None or update_process is not None:
            _poll_update()
        _send_remote_button()
        if not no_camera:
            _check_usb_power_warning()
            if state.usb_notice_until and now >= state.usb_notice_until:
                state.usb_notice_until = 0
                if current_screen in USB_NOTICE_SCREENS and not state.scanning:
                    _render_scan_overlay()
            if (
                not state.scanning
                and storage_location == 1
                and current_screen in {"ready-to-scan-local", "insert-film", "no-usb3-drive"}
            ):
                _check_usb3_speed_warning()
            if not state.scanning and not _menu_active() and now - self.last_resolution_check >= 0.5:
                try:
                    _select_resolution(GPIO.input(17))
                except Exception:
                    logging.exception("Cannot switch camera mode")
                    _camera_offline()
                self.last_resolution_check = now
        if shutting_down:
            _start_shutdown_timer()
            return False
        # The controller waits for HDMI acknowledgement before accepting a submenu key.
        if state.scanning:
            time.sleep(0.01)
        else:
            time.sleep(0.02 if _menu_active() else 0.1)
        return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-film-contents", action="store_true",
                        help=f"Allow blank frame detection to stop a short test roll after {EMPTY_GATE_FRAMES} empty frames")
    args = parser.parse_args()
    setup()
    if args.test_film_contents:
        logging.warning("Blank frame detection test enabled for this session. Skipping the 2,500-frame minimum.")
        state.roll.first_stop_frame = EMPTY_GATE_FRAMES

    stop_network_check = threading.Event()
    try:
        threading.Thread(target=ethernet_recovery.watch, args=(stop_network_check,), daemon=True).start()
        service = ServiceCycle()
        while service.step(time.monotonic()):
            pass
    except KeyboardInterrupt:
        print()
        sys.exit(1)
    finally:
        stop_network_check.set()
        shutting_down = True
        _start_shutdown_timer()
        _cancel_pairing_mode(redraw=False)
        _cancel_ssh(redraw=False)
        if pairing_requests is not None:
            pairing_requests.close()
        _wifi_cancel(redraw=False)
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
