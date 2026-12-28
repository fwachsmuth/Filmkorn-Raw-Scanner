"""Reserve rolls before capture and transfer closed files in lsyncd batches."""

from itertools import groupby
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import time
import uuid

from pairing import manage
from roll_receiver import Conflict, FRAME, LOG, MARKER, ROLL, frame_part, identity, queued_roll

RECEIVER = Path(__file__).with_name("roll_receiver.py")
USB = Path("/mnt/usb")
ERROR = Path("/run/filmkorn-transfer/error")
CONFLICT = ".filmkorn-conflict"
LAST_ROLL = Path.home() / ".config" / "filmkorn" / "last-roll"
# Release RAM regularly even when catching up after a disconnect. A whole
# backlog can take longer than the scanner's 15-second stall timer.
BATCH_FRAMES = {"@4K": 10, "@2K": 40}


def _next_roll_number():
    # Only the scanner holding the scan lock reserves rolls. Workers always
    # use the number recorded in the queue, even after a service restart.
    LAST_ROLL.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        previous = int(manage._read(LAST_ROLL))
    except ValueError:
        previous = 0
    number = previous + 1 if 0 <= previous < 999 else 1
    manage._write(LAST_ROLL, f"{number}\n".encode())
    return number


class Destination:
    def __init__(self, usb):
        self.usb = usb
        self.pin = manage.SSH / "filmkorn_destination_id"
        if usb:
            self.root = str(USB)
            self.rsync = "rsync"
        else:
            self.host = manage._read(manage.APP / ".user_and_host")
            manage._host(self.host)
            self.root = manage._destination(manage._read(manage.APP / ".scan_destination"))
            self.rsync = manage.rsync_path()
            self.ssh = ["ssh", "-i", str(manage.SSH / manage.IDENTITY), "-o", "BatchMode=yes",
                        "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10",
                        "-o", "ServerAliveCountMax=3", *manage.active_ssh_options(self.host, self.root)]

    def _command(self, action, name, roll_id, folder=None, **extra):
        if folder is not None:
            record = queued_roll(folder)
            if record["id"] != roll_id:
                raise Conflict("The queued roll changed")
            extra["roll_number"] = record.get("number")
            target = record["target"]
            if target.startswith("net:"):
                target, extra["roll_inode"] = target.rsplit(":", 1)
            extra["target"] = target
        elif not self.usb:
            extra["target"] = manage._read(self.pin)
        payload = json.dumps(dict(action=action, root=self.root, name=name, id=roll_id,
                                  usb=self.usb, rsync=self.rsync, **extra))
        if self.usb:
            return [sys.executable, "-B", str(RECEIVER), payload]
        # Send the same receiver with the request. No installed Mac service is needed.
        return ["/usr/bin/python3", "-c", RECEIVER.read_text(), payload]

    def _query(self, action, name, roll_id, **kwargs):
        cmd = self._command(action, name, roll_id, **kwargs)
        if not self.usb:
            cmd = [*self.ssh, self.host, shlex.join(cmd)]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=8, text=True)
        except subprocess.TimeoutExpired:
            raise OSError("Timed out contacting the scan destination") from None
        if result.returncode:
            if result.stderr.startswith("conflict "):
                raise Conflict(result.stderr.strip())
            raise OSError(result.stderr.strip() or "Cannot open the scan destination")
        return result.stdout.strip()

    def probe_mac(self, *, writable):
        if self.usb:
            raise ValueError("Expected a Mac destination")
        command = self._command("probe", "", "", writable=writable)
        return subprocess.run([*self.ssh, self.host, shlex.join(command)],
                              capture_output=True, text=True, timeout=10)

    def check_host_folder(self, host, destination):
        if self.usb or self.host != host or self.root != destination:
            raise Conflict("The selected scan folder changed")
        # The receiver checks the pin, including the volume and folder ID.
        self._query("identify", "", "")

    def reserve(self, queue, name):
        roll_id = uuid.uuid4().hex
        reserved, target = json.loads(self._query("reserve", name, roll_id))
        if not isinstance(target, str) or not target.startswith("usb:" if self.usb else "net:"):
            raise OSError("Unexpected destination identity")
        if not self.usb and not self.pin.exists():
            # Existing pairings first learn the volume at the next reservation.
            manage._write(self.pin, target.rsplit(":", 1)[0].encode())
        if (not ROLL.fullmatch(reserved) or not reserved.startswith(name[:-4] + " ")
                or not reserved.endswith(name[-4:])):
            raise OSError("Unexpected reservation reply")
        number = _next_roll_number()
        folder = queue / reserved
        folder.mkdir()
        with (folder / MARKER).open("x") as marker:
            json.dump(dict(id=roll_id, target=target, number=number), marker)
        return folder

    def send(self, source, name, roll_id, paths):
        batch = uuid.uuid4().hex
        snapshot = {p: p.lstat() for p in paths}
        if not all(stat.S_ISREG(s.st_mode) for s in snapshot.values()):
            raise Conflict("Unexpected file in scan queue")
        files = {p.name: s.st_size for p, s in snapshot.items()}
        cmd = self._command("receive", name, roll_id, source=str(source), files=files,
                            part=frame_part(paths[0].name) if name else None,
                            batch=batch, folder=source if name else None)
        if not self.usb:
            cmd = ["rsync", "-tW", "--protect-args", "--timeout=60", "-e", shlex.join(self.ssh),
                   "--rsync-path=" + shlex.join(cmd), "--", *map(str, paths), self.host + ":."]
        result = subprocess.run(cmd, capture_output=True, text=True)
        lines = result.stderr.splitlines()
        for line in lines:
            if line.startswith("conflict " + batch + " "):
                raise Conflict(line.split(" ", 2)[2])
        if result.returncode or "published " + batch not in lines:
            raise OSError(result.stderr.strip() or "No publication receipt")
        for path, before in snapshot.items():
            after = path.lstat()
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns):
                raise Conflict(f"Source changed during transfer at {path}")
            path.unlink()


def batches(queue):
    for folder in sorted(queue.iterdir()):
        if LOG.fullmatch(folder.name):
            yield queue, "", "", [folder]
        elif ROLL.fullmatch(folder.name):
            if folder.is_symlink() or not folder.is_dir():
                raise Conflict("Expected a roll directory in the scan queue")
            frames = sorted(p for p in folder.iterdir() if FRAME.fullmatch(p.name))
            if frames:
                roll_id = identity(folder)
                limit = BATCH_FRAMES[folder.name[-3:]]
                # Finish and acknowledge one part before sending the next.
                for _, group in groupby(frames, key=lambda p: frame_part(p.name)):
                    part = list(group)
                    for start in range(0, len(part), limit):
                        yield folder, folder.name, roll_id, part[start:start + limit]


def drain(queue, usb):
    destination = None
    for batch in batches(queue):
        destination = destination or Destination(usb)
        destination.send(*batch)
    (queue / CONFLICT).unlink(missing_ok=True)


def run(queue, usb):
    delay = 2
    while True:
        try:
            drain(queue, usb)
        except (Conflict, OSError, ValueError, subprocess.SubprocessError) as exc:
            if isinstance(exc, Conflict):
                (queue / CONFLICT).touch(exist_ok=True)
            try:
                first = next(batches(queue), None)
                if first:
                    oldest = first[3][0].relative_to(queue)
                else:
                    oldest = queue
            except (Conflict, OSError, ValueError):
                oldest = queue
            print(f"Retrying {oldest} in {delay}s. {exc}", file=sys.stderr, flush=True)
            try:
                ERROR.write_text(f"{oldest}\n{str(exc)[-512:]}")
            except OSError:
                pass  # A manually started worker may lack the systemd runtime directory.
            time.sleep(delay)
            delay = min(delay * 2, 30)
        else:
            ERROR.unlink(missing_ok=True)
            return


if __name__ == "__main__":
    run(manage.RAMDISK, sys.argv[1] == "usb")
