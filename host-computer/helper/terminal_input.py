"""Short numeric prompts in the Mac pairing window."""

import os
import re
import select
import shutil
import sys
import termios
import tty


def _key(fd):
    key = os.read(fd, 1)
    if not key or key == b"\x04":
        raise EOFError
    if key != b"\x1b":
        return key
    # Consume the entire cursor key, including Terminal's application mode.
    seq = b""
    while len(seq) < 16 and select.select([fd], [], [], .08)[0]:
        part = os.read(fd, 1)
        if not part:
            raise EOFError
        seq += part
        if seq not in (b"[", b"O") and seq[-1:] >= b"@":
            break
    return {b"[A": b"up", b"OA": b"up", b"[B": b"down", b"OB": b"down"}.get(seq, b"")


def number(prompt, *, rows=None):
    """Allow arrows for scanner rows. Show pairing digits only while editing."""
    code = rows is None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        if code:
            raise ValueError("Open the pairing app in Terminal to enter the code.")
        return re.sub(r"\x1b(?:\[|O)[0-9;]*[A-Za-z]", "", input(prompt))

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    value = ""
    moved = False
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while True:
            shown = value
            if code and len(value) > 3:
                shown = value[:3] + " " + value[3:]
            elif moved:
                title = rows[int(value) - 1]
                # Keep the ID visible and the editable prompt on one line.
                columns = shutil.get_terminal_size().columns or 80
                room = columns - len(prompt) - len(value) - 3
                if len(title) > room:
                    identifier = title.rsplit(" ", 1)[-1]
                    keep = room - len(identifier) - 2
                    title = title[:keep] + "… " + identifier if keep > 0 else identifier
                if room >= len(title):
                    shown += "  " + title
            print("\r\033[2K" + prompt + shown, end="", flush=True)
            key = _key(fd)
            if key in (b"\r", b"\n"):
                return value
            if not code and key.lower() in (b"q", b"r"):
                value, moved = key.decode().lower(), False
            elif rows and key in (b"up", b"down"):
                current = int(value) if value.isdecimal() else 1
                step = 1 if key == b"down" else -1
                value, moved = str((current - 1 + step) % len(rows) + 1), True
            elif key in (b"\x7f", b"\x08", b"\x15"):
                value, moved = ("" if key == b"\x15" or moved else value[:-1]), False
            elif key.isdigit():
                if moved or not value.isdecimal():
                    value, moved = "", False
                if len(value) < (6 if code else 8):
                    value += key.decode()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print("\r\033[2K" if code else "", end="" if code else "\n", flush=True)
