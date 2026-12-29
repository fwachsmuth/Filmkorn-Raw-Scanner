"""Frame numbering, exposure and progress for one scan on the Pi."""

from collections import deque
import time
from typing import Optional


EMPTY_GATE_FRAMES = 50


class DiskWait:
    def __init__(self, now):
        self.started = now
        self.next_check = now + 0.5


class Roll:
    def __init__(self, fps_window=0):
        self.token = None
        self.sequence = None
        self.path_pattern: Optional[str] = None
        self.next_frame = 0
        self.empty_frames = 0
        self.first_stop_frame = 2501
        self.warmup_needed = False
        self.exposure = None
        self.disk_wait = None
        self.last_progress = None
        self.idle_since = None
        self.stop_requested = False
        self._fps_history = deque(maxlen=fps_window) if fps_window > 0 else None
        self._reset_fps()

    def begin(self, sequence):
        self.next_frame = 1  # Reserve frame zero even without a reference.
        self.empty_frames = 0
        self.last_progress = time.monotonic()
        self.sequence = sequence
        self._reset_fps()
        self.warmup_needed = True

    def check_film_contents(self):
        # Skip frames that cannot contribute to the earliest possible stop.
        return self.next_frame >= self.first_stop_frame - EMPTY_GATE_FRAMES + 1

    def frame_saved(self, *, empty_gate=False):
        self.empty_frames = self.empty_frames + 1 if empty_gate else 0
        film_ended = self.next_frame >= self.first_stop_frame and self.empty_frames >= EMPTY_GATE_FRAMES
        self.next_frame += 1
        self.last_progress = time.monotonic()
        # Only the controller sequence wraps. File numbers keep increasing.
        self.sequence = (self.sequence + 1) & 0xffff
        return film_ended

    def _reset_fps(self):
        if self._fps_history is not None:
            self._fps_history.clear()
        self._fps_sum = 0.0
        self.fps_count = 0
        self.last_frame_time = None

    def average_fps(self, elapsed):
        fps = 1 / elapsed if elapsed > 0 else 0.0
        if self._fps_history is not None:
            self._fps_history.append(fps)
            self.fps_count = len(self._fps_history)
            return sum(self._fps_history) / self.fps_count
        self._fps_sum += fps
        self.fps_count += 1
        return self._fps_sum / self.fps_count
