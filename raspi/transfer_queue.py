"""Keep the scan lock until the last queued file has reached storage."""

import enum
import fcntl
import logging
import os
from pathlib import Path
import threading

from pairing import manage
import scan_transfer


def _pending_files(root):
    def failed(exc):
        raise exc

    for folder, _, files in os.walk(root, onerror=failed):
        for name in files:
            if name != scan_transfer.MARKER or not scan_transfer.ROLL.fullmatch(os.path.basename(folder)):
                yield name


def has_pending_files(root):
    try:
        return next(_pending_files(root), None) is not None
    except OSError:
        return True


class _TransferSync(threading.Thread):
    successful = False

    def run(self):
        try:
            os.sync()
        except OSError:
            logging.exception("Final sync failed. Keeping the scan lock until the next attempt.")
        else:
            self.successful = True


class DrainStatus(enum.Enum):
    IDLE = enum.auto()
    PENDING = enum.auto()
    NEEDS_SYNC = enum.auto()
    SYNCING = enum.auto()
    SYNC_FAILED = enum.auto()
    SYNCED = enum.auto()


class TransferQueue:
    def __init__(self):
        self.scan_lock = None
        self.draining = False
        self.pending_count = 0
        self.flush = None
        self.recovering = False

    def busy(self, root):
        return self.draining or has_pending_files(root)

    def hold_scan_lock(self):
        if self.scan_lock is not None:
            return True
        try:
            self.scan_lock = open(manage.LOCK, "a", opener=lambda path, flags:
                                  os.open(path, flags | os.O_NOFOLLOW, 0o600))
            fcntl.flock(self.scan_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            self.release_scan_lock()
            logging.warning("Could not lock the transfer queue: %s", exc)
            return False

    def release_scan_lock(self):
        if self.scan_lock is not None:
            self.scan_lock.close()
            self.scan_lock = None

    def begin_recovery(self):
        self.draining = self.recovering = True
        self.hold_scan_lock()

    def begin_scan(self):
        if not self.hold_scan_lock():
            return False
        # A sync that started before this continuation cannot cover its new frames.
        self.flush = None
        self.pending_count = 0
        self.draining = False
        return True

    def check_after_stop(self, root, raws_path, *, continuing):
        self.draining = self.draining or continuing or has_pending_files(root) or bool(
            raws_path and (Path(raws_path).parent / scan_transfer.MARKER).exists())

    def poll(self, root):
        count = 0
        conflict = False
        for name in _pending_files(root):
            if name == scan_transfer.CONFLICT:
                conflict = True
            else:
                count += 1
        if count or conflict:
            self.draining = True
            self.hold_scan_lock()
            self.pending_count = count
            self.flush = None
            return DrainStatus.PENDING
        if not self.draining:
            return DrainStatus.IDLE
        self.pending_count = 0
        if self.flush is None:
            return DrainStatus.NEEDS_SYNC
        if self.flush.is_alive():
            return DrainStatus.SYNCING
        if not self.flush.successful:
            self.flush = None
            return DrainStatus.SYNC_FAILED
        return DrainStatus.SYNCED

    def start_sync(self):
        self.flush = _TransferSync(daemon=True)
        self.flush.start()

    def finish_drain(self):
        self.flush = None
        self.draining = False
        self.release_scan_lock()
