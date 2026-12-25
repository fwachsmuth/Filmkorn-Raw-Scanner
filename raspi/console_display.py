"""Draw on the Pi console while the camera preview is stopped."""

import fcntl
import os
from pathlib import Path
import struct


def framebuffer(render):
    from scanner_overlays import rgb565

    with open("/dev/fb0", "r+b", buffering=0) as fb:
        # FBIOGET_VSCREENINFO. Only draw on a packed, unpanned RGB565 console.
        info = struct.unpack_from("=21I", fcntl.ioctl(fb, 0x4600, bytes(160)))
        width, height = info[:2]
        stride = int(Path("/sys/class/graphics/fb0/stride").read_text())
        if ((width, height) not in ((800, 480), (640, 480)) or stride != width * 2
                or info[2:] != (width, height, 0, 0, 16, 0, 11, 5, 0, 5, 6, 0, 0, 5, 0, 0, 0, 0, 0)):
            raise ValueError("Unsupported console layout")
        if fb.write(rgb565(render((width, height)))) != stride * height:
            raise OSError("Incomplete console write")


def text(*lines):
    # Never create a regular file on a system without a virtual console.
    with os.fdopen(os.open("/dev/tty1", os.O_WRONLY | os.O_NOCTTY), "w") as tty:
        tty.write("\033[2J\033[H\n\n  " + "\n  ".join(lines) + "\n")
