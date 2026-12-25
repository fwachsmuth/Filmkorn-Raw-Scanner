"""I²C packet formats shared with scan-controller.ino."""

import enum
import struct
from typing import NamedTuple, Optional


class Command(enum.Enum):
    # The Pi polls the controller for commands.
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
    EEPROM_WRITE_CHUNK = 150  # Offset, data and CRC-8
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
    PANEL_EVENT = 83
    STANDBY = 84
    WAKE = 85
    SSH_ENTER = 86
    SSH_CANCEL = 87
    PANEL_STATUS = 147
    PANEL_ACK = 148
    READY_FRAME = 141
    TRANSPORT_STATUS = 142
    CONFIGURE = 143
    ARM = 144
    ABORT_SCAN = 145
    STEP_TIMING = 146
    TOGGLE_EXPOSURE = 74  # Arduino → Pi: long LIGHT with current pot reading
    REMOTE_ENTER = 75
    REMOTE_PREV = 76
    REMOTE_NEXT = 77
    REMOTE_CONFIRM = 78
    REMOTE_CANCEL = 79


class Page(enum.IntEnum):
    # MenuState on the controller
    IDLE, MAIN, UPDATE, PAIRING, AWB, TARGET, WIFI, LOGS, UNPAIR, LOCALE, FILMEND, REMOTE = range(12)
    TRANSPORT, MAINTENANCE, CONNECTIONS, CALIBRATE = range(12, 16)
    SSH = 16


POLL_SIZE = 5
TRANSPORT_STATUS_SIZE = 13
STEP_TIMING_SIZE = 11
PANEL_STATUS_SIZE = 14
_SCAN_COMMANDS = (Command.START_SCAN.value, Command.SHOOT_RAW.value, Command.STOP_SCAN.value)


def crc8(data) -> int:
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


class PanelStatus(NamedTuple):
    session: int
    revision: int
    page: int
    row: int
    event: int
    count: int
    duty: int


def decode_poll(response):
    """Check the command complement and the CRC on scan commands."""
    if len(response) != POLL_SIZE or (response[0] ^ response[4]) != 0xFF:
        return None
    if response[0] in _SCAN_COMMANDS and crc8(response[:3]) != response[3]:
        return None
    return response[:4]


def decode_motor_calibration(reply) -> Optional[int]:
    value = reply[1]
    if reply[2] != (value ^ 255) or crc8(reply[:3]) != reply[3]:
        return None
    return value


def decode_transport_status(data) -> Optional[TransportStatus]:
    if len(data) != TRANSPORT_STATUS_SIZE or data[0] != Command.TRANSPORT_STATUS.value:
        return None
    if crc8(data[:-1]) != data[-1]:
        return None
    return TransportStatus(*struct.unpack("<BBBIHH", bytes(data[1:-1])))


def transport_stopped(data) -> Optional[bool]:
    # STEP_TIMING reports both single steps and continuous winding.
    if (len(data) != STEP_TIMING_SIZE or data[0] != Command.STEP_TIMING.value
            or crc8(data[:-1]) != data[-1]):
        return None
    return not data[1] & 3


def encode_transport(command, token, extra=b""):
    """Include the command byte in the CRC. SMBus sends it separately."""
    data = list(struct.pack("<I", token) + extra)
    data.append(crc8([command.value] + data))
    return data


def decode_panel_status(data, expected_count) -> Optional[PanelStatus]:
    if len(data) != PANEL_STATUS_SIZE or data[:2] != [Command.PANEL_STATUS.value, 1]:
        return None
    if data[-1] != crc8(data[:-1]):
        return None
    panel = PanelStatus(*struct.unpack("<IHBBBBB", bytes(data[2:-1])))
    if panel.count == expected_count and panel.row < panel.count and panel.page < len(Page):
        return panel
    return None


def panel_reply(panel: PanelStatus):
    """Translate a panel event into the four bytes expected by legacy command handlers."""
    if panel.event == Command.MOTOR_CALIB_RESULT.value:
        result = [panel.event, panel.duty, panel.duty ^ 255]
        return result + [crc8(result)]
    return [panel.event, panel.count, 0, 0]
