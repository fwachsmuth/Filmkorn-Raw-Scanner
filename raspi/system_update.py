#!/usr/bin/python3
"""The first system transaction is deliberately limited to one reviewed rsync upgrade."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen


REPO = Path("/home/pi/Filmkorn-Raw-Scanner")
PLAN = "raspi/ota-updating/system.json"
SIGNERS = Path("/etc/filmkorn/system-signers")
BASE = Path("/etc/filmkorn/system-base.json")
PENDING = Path("/var/lib/filmkorn/system-update")
HOLD = Path("/run/filmkorn-system-check")
PERMIT = Path("/run/filmkorn-system-start")
BOOT = Path("/boot/firmware")
MODEL = Path("/proc/device-tree/model")
OLD = "3.4.1+ds1-5"
NEW = "3.5.0+ds1-0+deb13u2"
DEB = f"rsync_{NEW}_arm64.deb"
BEFORE = "ac765418c6d1d73b1686cd9d2d7d2514135dc6d5aedee11a96b12176a09188a9"
AFTER = "756fbe621c33857d396bfd8cefe12157535fa0d37d1f0c1536e6ce7dd48b8101"
# The two inventory hashes also pin every dependency. A new transaction
# requires review of its maintainer scripts and recovery policy first.
PILOT = {
    "minimum_updater": "v1.5.0", "os": "debian-13", "arch": "arm64",
    "models": ["Raspberry Pi 4 Model B", "Raspberry Pi 5 Model B", "Raspberry Pi Compute Module 4"],
    "from_inventory": BEFORE, "to_inventory": AFTER,
    "reboot": False, "restart": ["filmkorn-lsyncd", "filmkorn-scanner"],
    "packages": [{"name": "rsync", "from": OLD, "version": NEW, "bytes": 479932,
                  "sha256": "6c9e5a493bfa1aa4ee508d0fa37cc94f36fd051eebcce80922dc70a74911cd55"}],
}
PACKAGE = PILOT["packages"][0]
ENV = dict(os.environ, LC_ALL="C", DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")


def read(*command):
    return subprocess.check_output(command, env=ENV, text=True, timeout=60).strip()


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_record(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    sync_dir(path.parent)


def validate_plan(text):
    # Reject duplicate fields, unknown options and type coercion (0 vs false).

    def unique(items):
        require(len(items) == len(dict(items)), "Duplicate system update field")
        return dict(items)

    actual = json.loads(text, object_pairs_hook=unique)
    require(json.dumps(actual, sort_keys=True) == json.dumps(PILOT, sort_keys=True),
            "Unsupported system update plan")


def signed_plan(git, tag, revision, tag_object):
    entry = git("ls-tree", revision, "--", PLAN)
    if not entry:
        return False
    require(entry.startswith("100644 blob "), "Invalid system plan file")
    # The *installed* trust file authorizes the release. Never take a key
    # from the proposed checkout. A Git SSH signature covers the tag name,
    # exact commit and thus the immutable tree containing the package list.
    # The installer and the boot helper run as root.
    require(SIGNERS.is_file() and not SIGNERS.is_symlink() and SIGNERS.stat().st_uid == os.geteuid()
            and not SIGNERS.stat().st_mode & 0o022, "Missing trusted system release key")
    raw = git("cat-file", "tag", tag_object)
    payload, marker, signature = raw.partition("-----BEGIN SSH SIGNATURE-----")
    require(marker and payload.startswith(f"object {revision}\ntype commit\ntag {tag}\n"),
            "Expected an SSH-signed tag for this release")
    with tempfile.NamedTemporaryFile() as proof:
        proof.write((marker + signature + "\n").encode())
        proof.flush()
        subprocess.run(["ssh-keygen", "-Y", "verify", "-f", SIGNERS, "-I", "filmkorn-system",
                        "-n", "git", "-s", proof.name], input=payload.encode(), check=True)
    validate_plan(git("show", revision + ":" + PLAN))
    return True


def inventory(*, recovery=False):
    """Fingerprint installed versions, including multiarch names, in byte order."""
    rows = read("dpkg-query", "-W", r"-f=${db:Status-Abbrev}${binary:Package}=${Version}\n")
    packages = {}
    for row in rows.splitlines():
        status, item = row[:3], row[3:]
        if status == "rc ":
            continue
        name, version = item.split("=", 1)
        if status != "ii ":
            # Only the approved package and pending triggers from its own
            # unpack can be unfinished in a recoverable transaction.
            require(recovery and ((name == "rsync" and status in ("iU ", "iF ", "iHR", "iUR"))
                                  or (name == "man-db" and status in ("it ", "iW "))), "Unexpected dpkg state: " + row)
        packages[name] = version
    data = "".join(sorted(f"{key}={value}\n" for key, value in packages.items()))
    return hashlib.sha256(data.encode()).hexdigest()


def record_base():
    digest = inventory()
    write_record(BASE, {"inventory_sha256": digest})


def check_platform():
    info = platform.freedesktop_os_release()
    require((info["ID"], info["VERSION_ID"]) == ("debian", "13")
            and read("dpkg", "--print-architecture") == "arm64", "Unsupported system")
    model = MODEL.read_text().rstrip("\0")
    require(any(model == m or model.startswith(m + " Rev ") for m in PILOT["models"]),
            "Unsupported scanner board")
    suffix = "2712" if model.startswith("Raspberry Pi 5 ") else "v8"
    require(platform.release() == "6.12.47+rpt-rpi-" + suffix, "Unexpected running kernel")
    require(not BOOT.is_symlink() and BOOT.is_mount()
            and read("findmnt", "-rn", "-M", BOOT, "-o", "FSTYPE,FSROOT") == "vfat /"
            and (BOOT / "config.txt").is_file() and (BOOT / "cmdline.txt").is_file(),
            "Boot partition unavailable")
    require(shutil.disk_usage(BOOT).free >= 16 << 20 and shutil.disk_usage(PENDING.parent).free >= 128 << 20,
            "Insufficient free space on the SD card")
    # Debian's rsync.service has ConditionPathExists=/etc/rsyncd.conf.
    # A configured daemon needs a different restart policy.
    require(not os.path.lexists("/etc/rsyncd.conf")
            and read("systemctl", "show", "-p", "ActiveState", "--value", "rsync.service") == "inactive",
            "The rsync daemon must remain inactive")


@contextmanager
def package_lock():
    """Hold the same POSIX frontend lock as apt, including across dpkg calls."""
    with open("/var/lib/dpkg/lock-frontend", "r+b") as frontend:
        fcntl.lockf(frontend, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Probe the backend, then release it for dpkg itself.
        with open("/var/lib/dpkg/lock", "r+b") as backend:
            fcntl.lockf(backend, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def healthy():
    require(not read("dpkg", "--audit"), "Incomplete package transaction")
    require(not read("dpkg", "--verify", "rsync"), "Modified rsync files")
    digest = inventory()
    require(digest in (BEFORE, AFTER), "Unsupported package versions")
    return digest


def verify_deb(path):
    require(not path.is_symlink() and path.stat().st_size == PACKAGE["bytes"]
            and hashlib.sha256(path.read_bytes()).hexdigest() == PACKAGE["sha256"],
            "Invalid rsync download")


def simulate(path):
    verify_deb(path)
    output = read("apt-get", "-o", "Dir::Etc::sourceparts=-", "-o", "Dir::Etc::sourcelist=/dev/null",
                  "--simulate", "--no-download", "--no-install-recommends", "--no-remove",
                  "--only-upgrade", "install", path)
    actions = [line for line in output.splitlines() if line.startswith(("Inst ", "Conf ", "Remv ", "Purg "))]
    require(actions == [f"Inst rsync [{OLD}] ({NEW} local-deb [arm64])",
                        f"Conf rsync ({NEW} local-deb [arm64])"], "Unexpected APT transaction")


def stage(directory, tag):
    check_platform()
    with package_lock():
        if healthy() == AFTER:
            return False
    directory.mkdir(mode=0o700)
    path = directory / DEB
    url = f"https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/{tag}/{DEB}"
    with urlopen(url, timeout=30) as response, path.open("xb") as file:
        file.write(response.read(PACKAGE["bytes"] + 1))
        file.flush()
        os.fsync(file.fileno())
    simulate(path)
    return True


def recheck(directory, needed):
    check_platform()
    with package_lock():
        require(healthy() == (BEFORE if needed else AFTER), "System changed during update")
        if needed:
            simulate(directory / DEB)


def apply(directory, *, recovery=False):
    """Use only the staged bytes. No dependency resolver can add packages here."""
    path = directory / DEB
    verify_deb(path)
    check_platform()
    with package_lock():
        if recovery:
            current = inventory(recovery=True)
            require(current in (BEFORE, AFTER), "Unexpected recovery inventory")
            if current == AFTER and not read("dpkg", "--audit"):
                require(healthy() == AFTER, "System verification failed")
                return  # Interrupted during the final startup check.
        else:
            require(healthy() == BEFORE, "System changed before installation")
            simulate(path)
        # The approved upgrade has no interactive scripts. Preserve local
        # configuration and let dpkg handle its own deferred triggers.
        env = dict(ENV, DPKG_FRONTEND_LOCKED="true")
        subprocess.run(["dpkg", "--force-confold", "--install", path], env=env,
                       stdin=subprocess.DEVNULL, check=True)
        require(healthy() == AFTER, "System verification failed")
        check_platform()


if __name__ == "__main__":
    if sys.argv[1:] == ["--manifest"]:
        print(json.dumps(PILOT, indent=2))
    elif sys.argv[1:] == ["--record-base"]:
        record_base()
    elif sys.argv[1:] == ["--check-base"]:
        require(not read("dpkg", "--audit")
                and json.loads(BASE.read_text()) == {"inventory_sha256": inventory()},
                "System inventory changed since service installation")
    elif sys.argv[1:] == ["--report"]:
        if os.environ.get("SERVICE_RESULT") != "success" and PENDING.exists():
            with open("/dev/tty1", "w") as screen:
                print("System update interrupted. Use a recovery SD card.", file=screen)
    elif sys.argv[1:] == ["--recover"]:
        # This copy runs from root-owned storage before any checkout code.
        os.chdir(REPO)
        def git(*args):
            return read("sudo", "-u", "pi", "git", "--no-replace-objects", *args)
        job = json.loads((PENDING / "job.json").read_text())
        require(git("rev-parse", "HEAD") == job["revision"] and not git("status", "--porcelain")
                and signed_plan(git, job["tag"], job["revision"], job["new_tag"]),
                "Cannot recover a different release")
        os.execv("/bin/bash", ["bash", "raspi/ota-updating/update.sh", "--recover"])
    else:
        sys.exit("Expected --manifest, --record-base, --check-base, --recover or --report")
