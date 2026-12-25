"""Compile the controller with simulated pins, timer and Wire callbacks."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
SKETCH = HERE.parents[1] / "scan-controller" / "scan-controller.ino"


@unittest.skipUnless(shutil.which("c++"), "Requires a C++ compiler")
class ControllerFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        build = Path(temp.name)
        for header in ("avr/io.h", "util/atomic.h", "Wire.h", "EEPROM.h"):
            path = build / header
            path.parent.mkdir(exist_ok=True)
            path.touch()

        # Arduino inserts forward declarations after the sketch's type definitions.
        source = SKETCH.read_text()
        functions = list(re.finditer(r"^(\w+ \w+\([^()]*\))\s*\{", source, re.M))
        declarations = "".join(f[1] + ";\n" for f in functions)
        start = functions[0].start()
        (build / "controller.inc").write_text(source[:start] + declarations + source[start:])
        cls.binary = build / "transport"
        subprocess.run(["c++", "-std=c++17", "-O2", "-I", build, HERE / "transport.cpp",
                        "-o", cls.binary], check=True)


class Transport(ControllerFixture):
    def test_transport(self):
        for case in ("standby", "eeprom-bounds", "empty-gate", "wind-light", "wind-remote", "wind-scan",
                     "threshold", "first-edge", "partial-abort", "partial-timeout",
                     "direction-change", "held-stop", "ramp", "reverse", "calibration", "menu-reject",
                     "reverse-setup", "reverse-arm", "release-reverse",
                     "threading", "inverted", "disabled", "film-wrap", "short-roll", "scan-bounce", "scan-return",
                     "tail", "tail-return", "return-at-stop", "return-at-eject",
                     "eject", "wrap", "debounce", "eeprom", "normal", "early", "missed",
                     "sticky-stop", "disconnect", "abort", "setup", "speed-pots", "speed-change"):
            with self.subTest(case=case):
                subprocess.run([self.binary, case], timeout=10, check=True)
