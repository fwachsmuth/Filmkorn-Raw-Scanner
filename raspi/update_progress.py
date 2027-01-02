"""Local firmware update display for the installer and scanner startup."""

import json
import logging
from pathlib import Path
import subprocess
import sys
import threading

import console_display

# Import the graphics libraries while the scanner can still show its own UI.
try:
    import scanner_overlays
except Exception:
    scanner_overlays = None


APP = Path(__file__).resolve().parent
STEPS = ("prepare", "controller", "services", "startup")


def _messages():
    try:
        code = (APP / ".locale").read_text().strip()
    except (OSError, UnicodeError):
        code = "en"
    if code not in ("de", "es", "fr", "it"):
        code = "en"
    return json.loads((APP / "locales" / (code + ".json")).read_text())


class Progress:
    def __init__(self):
        self.steps = STEPS
        self.messages = None
        self.done = threading.Event()
        self.worker = None

    def stop(self):
        if self.worker:
            self.done.set()
            if self.worker.is_alive():
                self.worker.join()
            self.worker = None

    def show(self, stage, *, animate=True):
        self.stop()
        try:
            # Keep the installed version's strings when checkout replaces the files.
            if self.messages is None:
                self.messages = _messages()
            if stage == "packages":
                self.steps = ("packages", "startup")
            elif stage == "verifying":
                self.steps = ("prepare", "verifying", "controller", "services", "startup")
            step = self.steps.index(stage) + 1 if stage in self.steps else None
            title = self.messages["update.title" if step else "update.failed"]
            message = self.messages["update." + stage]
            hint = self.messages["update.recovery-hint" if stage in ("recovery", "system-recovery") else "update.power"]
            self._present(title, message, hint, step, animate)
        except InterruptedError:
            # The installer uses this exception to start rollback on SIGTERM.
            raise
        except Exception as exc:
            logging.info("Cannot show update progress (%s)", exc)

    def _present(self, title, message, hint, step, animate):
        def draw(tick):
            console_display.framebuffer(lambda size: scanner_overlays.update_progress(
                title, message, hint, step, len(self.steps), tick, size=size))

        if scanner_overlays:
            try:
                draw(0 if animate else None)
            except InterruptedError:
                raise
            except Exception as exc:
                logging.info("Using text for update progress (%s)", exc)
            else:
                if animate and step:
                    self.done.clear()
                    self.worker = threading.Thread(target=self._refresh, args=(draw,), daemon=True)
                    self.worker.start()
                return
        count = f" ({step}/{len(self.steps)})" if step else ""
        console_display.text(title + count, message, hint)

    def _refresh(self, draw):
        tick = 0
        while not self.done.wait(.25):
            tick += 1
            try:
                draw(tick)
            except Exception:
                return


def during_restart():
    # Both generations of updater wait for scanner startup in this transient unit.
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", "filmkorn-update.service"],
                              timeout=1).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


if __name__ == "__main__":
    # Older installers can only reach the new display through their checkout hooks.
    Progress().show(sys.argv[1], animate=False)
