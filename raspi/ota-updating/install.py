"""Install a confirmed release while holding the scanner's maintenance lock."""

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scanner_releases as releases
import system_update as system
from update_progress import Progress


SCANNER = "filmkorn-scanner.service"
SYNC = "filmkorn-lsyncd.service"
WORK = Path("/var/lib/filmkorn/update")
LOCK = Path("/tmp/filmkorn-scan.lock")
HOOKS = Path("raspi/ota-updating")
UNIT = Path("/etc/systemd/system")
WIFI = ("hostapd.service", "dnsmasq.service")
FIRMWARE = ["python3", "-B", "raspi/controller_firmware.py", "--power-on"]


def run(*command, **kwargs):
    print("Running", *command, flush=True)
    subprocess.run(command, check=True, **kwargs)


def output(*command):
    return subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def git(*args):
    return output("sudo", "-u", "pi", "git", "--no-replace-objects", *args)


def verify_storage():
    if not os.path.samefile(9, LOCK):
        raise RuntimeError("The updater needs the scan lock")
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    run("sudo", "-u", "pi", "python3", "-B", "raspi/storage_guard.py", "update")


def clean():
    if git("status", "--porcelain"):
        raise RuntimeError("The scanner checkout has local changes")


def fetch(tag, revision, previous):
    dev = any(Path("/home/pi/.ssh").glob("id_filmkorn-scanner-dev_ed25519*"))
    current = releases.installed_tag(git("tag", "--points-at", previous).splitlines())
    if not releases.newer(current, tag, development=dev) or revision == previous:
        raise ValueError("Select a newer scanner release from a known installed version")
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid revision")
    ref = f"refs/tags/{tag}"
    url = git("remote", "get-url", "origin")
    if url.startswith("git@github.com:") and not dev:
        url = "https://github.com/" + url.split(":", 1)[1]
    git("fetch", "--no-tags", "--no-recurse-submodules", "--", url, ref)
    if git("rev-parse", "--verify", "FETCH_HEAD^{commit}") != revision:
        raise RuntimeError("The selected release changed. Choose a version again.")
    # Older installers can unmount the RAM disk and start the scanner without a health check.
    git("cat-file", "-e", revision + ":raspi/controller_firmware.py")
    git("cat-file", "-e", revision + ":raspi/systemd/storage-guard.sh")
    unit = git("show", revision + ":raspi/systemd/" + SCANNER)
    if "Type=notify" not in unit.splitlines():
        raise RuntimeError("This release cannot confirm startup")
    return git("rev-parse", "--verify", "FETCH_HEAD"), git("tag", "--list", tag, "--format=%(objectname)")


def active(unit):
    return output("systemctl", "show", "--property=ActiveState", "--value", unit)


def stop():
    run("systemctl", "stop", SCANNER)
    if active(SCANNER) != "inactive":
        raise RuntimeError("Scanner still running")


def start():
    # Type=notify reports ready only after the controller has accepted its settings.
    run("systemctl", "reset-failed", SCANNER)
    # A reboot releases the lock even if power failed during startup.
    with (WORK / "starting").open("w") as permit:
        fcntl.flock(permit, fcntl.LOCK_EX)
        run("systemctl", "start", SCANNER)
    identity = None
    for _ in range(6):
        props = output("systemctl", "show", "-p", "Type,ActiveState,InvocationID,NRestarts", SCANNER)
        values = dict(line.split("=", 1) for line in props.splitlines())
        if (values["Type"] != "notify" or values["ActiveState"] != "active"
                or not values["InvocationID"] or values["NRestarts"] != "0"
                or (identity and values["InvocationID"] != identity)):
            raise RuntimeError("Scanner failed during startup")
        identity = values["InvocationID"]
        time.sleep(1)
    if active(SCANNER) != "active" or active(SYNC) != "active":
        raise RuntimeError("Scanner or file transfer service failed")


def installed_files():
    for name in ("filmkorn-create-ramdisk.sh", "mount-largest-usb.sh", "filmkorn-sleep.sh",
                 "filmkorn-wake.sh", "filmkorn-otp", "filmkorn-otp-revoke.sh", "filmkorn-otp-schedule.sh"):
        yield Path("/usr/local/sbin") / name
    yield Path("/usr/local/sbin/filmkorn-system-update")
    yield system.BASE
    yield system.SIGNERS
    for name in (SCANNER, SYNC, "filmkorn-system-update.service", "filmkorn-ramdisk.service", "filmkorn-sleep.service",
                 "filmkorn-wake.service", "filmkorn-otp-schedule.service", "lsyncd.service",
                 "filmkorn-wifi@.service", "usb-mount-largest@.service", "usb-umount@.service"):
        yield UNIT / name
        yield UNIT / "multi-user.target.wants" / name
    yield UNIT / "ssh.service.d/filmkorn-otp.conf"
    yield UNIT / "ssh.service.d/filmkorn-pairing.conf"
    yield Path("/etc/udev/rules.d/99-usb-mount-largest.rules")
    yield Path("/etc/polkit-1/rules.d/50-filmkorn-network-manager.rules")
    yield Path("/etc/avahi/avahi-daemon.conf")
    yield Path("/etc/avahi/services/filmkorn.service")


def service_files(restore=False):
    for path in installed_files():
        saved = WORK / "files" / path.relative_to("/")
        src, dest = (saved, path) if restore else (path, saved)
        if os.path.lexists(src):
            dest.parent.mkdir(parents=True, exist_ok=True)
            run("cp", "-a", "--remove-destination", src, dest)
        elif restore:
            path.unlink(missing_ok=True)
    if restore:
        run("systemctl", "daemon-reload")
        run("udevadm", "control", "--reload-rules")
        run("systemctl", "try-restart", "avahi-daemon.service")
        run("systemctl", "restart", SYNC)


def wifi_state(unit):
    # is-enabled prints disabled and masked with a nonzero exit status.
    result = subprocess.run(["systemctl", "is-enabled", unit], text=True, stdout=subprocess.PIPE)
    state = result.stdout.strip()
    if not state and output("systemctl", "show", "--property=LoadState", "--value", unit) == "not-found":
        return "not-found"
    if state not in ("enabled", "disabled", "masked", "masked-runtime", "not-found"):
        raise RuntimeError(f"Unknown service state for {unit}")
    return state


def save(state, stage):
    print(f"Update stage: {stage}", flush=True)
    state["stage"] = stage
    temp = WORK / "status.tmp"
    with temp.open("w") as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(WORK / "status.json")
    directory = os.open(WORK, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def mask_wifi(state):
    for unit in WIFI:
        enabled = wifi_state(unit)
        if enabled not in ("enabled", "disabled"):
            continue
        state["wifi"][unit] = (enabled, active(unit))
        save(state, "mask " + unit)
        run("systemctl", "disable", "--now", unit)
        run("systemctl", "mask", "--runtime", unit)


def restore_wifi(state, rollback=False):
    for unit, (enabled, status) in state["wifi"].items():
        # Only units that were initially unmasked appear here. Restrict
        # cleanup to /run even if a persistent mask has since been added.
        if wifi_state(unit) in ("masked", "masked-runtime"):
            run("systemctl", "unmask", "--runtime", unit)
        if rollback:
            if enabled == "enabled":
                run("systemctl", "enable", unit)
            if status == "active":
                run("systemctl", "start", unit)
        if wifi_state(unit) != (enabled if rollback else "disabled"):
            raise RuntimeError(f"Cannot restore {unit}")


def rollback(state, progress):
    save(state, "rollback")
    if state.get("starting"):
        stop()
    elif active(SCANNER) != "inactive":
        if not state.get("checkout") and active(SCANNER) == "active":
            return  # Failed stop. Nothing has been installed.
        raise RuntimeError("Cannot confirm scanner shutdown")
    progress.show("rollback", animate=False)
    if state.get("checkout"):
        if git("rev-parse", "HEAD") != state["previous"] or state.get("branch"):
            git("checkout", "--no-overwrite-ignore", state["branch"] or state["previous"])
        if git("rev-parse", "HEAD") != state["previous"]:
            raise RuntimeError("Could not restore the previous checkout")
        clean()
    if state.get("tag_changed"):
        ref = "refs/tags/" + state["tag"]
        if state["old_tag"]:
            git("update-ref", ref, state["old_tag"], state["new_tag"])
        else:
            git("update-ref", "-d", ref, state["new_tag"])
    if state.get("installing"):
        service_files(restore=True)
    if state.get("programming"):
        run(*FIRMWARE)
    start()


def install(state, progress):
    save(state, "stop")
    stop()
    progress.show("prepare")
    verify_storage()
    clean()
    if git("rev-parse", "HEAD") != state["previous"]:
        raise RuntimeError("The checkout changed during admission")
    state["checkout"] = True
    save(state, "checkout")
    git("checkout", "--detach", "--no-overwrite-ignore", state["revision"])
    if git("rev-parse", "HEAD") != state["revision"]:
        raise RuntimeError("The installed revision does not match the confirmed release")
    if state["new_tag"] != state["old_tag"]:
        git("update-ref", "refs/tags/" + state["tag"], state["new_tag"], state["old_tag"])
        state["tag_changed"] = True
    save(state, "preflight")
    hook_env = dict(os.environ, FILMKORN_UPDATE_DISPLAY="1")
    if state.get("system"):
        if (HOOKS / "system.json").read_text().strip() != git("show", state["revision"] + ":" + system.PLAN):
            raise RuntimeError("The package plan changed after verification")
        progress.show("verifying")
        system.recheck(WORK / "payload", state["needed"])
        hook_env["FILMKORN_SYSTEM_READY"] = "1"
    run("bash", HOOKS / "preflight.sh", "--managed", pass_fds=(9,), env=hook_env)
    mask_wifi(state)
    verify_storage()
    if active(SCANNER) != "inactive":
        raise RuntimeError("Scanner restarted before programming")
    state["programming"] = True
    save(state, "controller")
    progress.show("controller")
    run(*FIRMWARE)
    save(state, "postflight")
    run("bash", HOOKS / "postflight.sh", "--managed", pass_fds=(9,), env=hook_env)
    progress.show("services")
    restore_wifi(state)
    state["installing"] = True
    save(state, "services")
    boot = HOOKS / "boot_settings.py"
    # The target release supplies the migration. Earlier releases may lack it.
    defer_boot = boot.is_file()
    options = ["--defer-boot"] if defer_boot else []
    run("bash", "raspi/systemd/install_services.sh", *options, pass_fds=(9,))
    verify_storage()
    state["starting"] = True
    save(state, "startup")
    progress.show("startup", animate=False)
    if state.get("needed"):
        system.HOLD.touch()
    start()
    if defer_boot:
        run("python3", "-B", boot)
    if state.get("needed"):
        # The target has passed the same startup test as a firmware-only
        # release. No package writes are allowed inside firmware rollback.
        save(state, "handoff")
        stop()
        run("systemctl", "stop", SYNC)
        if active(SYNC) != "inactive":
            raise RuntimeError("Cannot stop transfers")
        verify_storage()
        clean()
        verify_target(state)
        system.recheck(WORK / "payload", True)
        system.write_record(WORK / "payload/job.json", state)
    else:
        save(state, "complete")


def snapshot(state):
    WORK.mkdir(mode=0o700, parents=True)
    try:
        save(state, "snapshot")
        service_files()
    except Exception:
        shutil.rmtree(WORK)
        raise


def legacy_services():
    """Finish an older updater's installation before its EXIT trap restarts the scanner."""
    if active(SCANNER) != "inactive":
        raise RuntimeError("Scanner restarted before service installation")
    state = {"legacy": True}
    snapshot(state)
    try:
        save(state, "services")
        run("bash", "raspi/systemd/install_services.sh", "--defer-boot", pass_fds=(9,))
        save(state, "startup")
        start()
        run("python3", "-B", HOOKS / "boot_settings.py")
        save(state, "complete")
    except Exception as exc:
        state["failure"] = f'{state["stage"]}: {exc}'
        try:
            stop()
            service_files(restore=True)
        except Exception as error:
            state["errors"] = [str(error)]
            save(state, "recovery required")
            raise
        # Return failure to the original updater. It restores its checkout
        # and starts the old scanner, which verifies its own controller image.
        shutil.rmtree(WORK)
        raise
    shutil.rmtree(WORK)


def verify_target(state):
    if (git("rev-parse", "HEAD") != state["revision"]
            or git("rev-parse", "refs/tags/" + state["tag"]) != state["new_tag"]
            or not system.signed_plan(git, state["tag"], state["revision"], state["new_tag"])):
        raise RuntimeError("System update target changed")


def finish_system(progress, *, recovery=False):
    """From here on, only the matching release can run. Never restore Git."""
    pending = system.PENDING
    try:
        job = json.loads((pending / "job.json").read_text())
        if job["stage"] != "handoff" or not job["needed"]:
            raise RuntimeError("Missing scanner startup confirmation")
        if recovery:
            attempt = pending / "attempted"
            # One durable attempt, even if power is lost again.
            attempt.touch(exist_ok=False)
            system.sync_dir(pending)
        verify_storage()
        clean()
        verify_target(job)
        if active(SCANNER) != "inactive" or active(SYNC) != "inactive":
            raise RuntimeError("Scanner services must be stopped")
        system.HOLD.touch()
        progress.show("packages")
        system.apply(pending, recovery=recovery)
        verify_storage()
        verify_target(job)
        progress.show("startup", animate=False)
        WORK.mkdir(mode=0o700, exist_ok=True)
        system.PERMIT.touch()
        run("systemctl", "start", SYNC)
        start()
        system.PERMIT.unlink()
        system.recheck(pending, False)
        system.record_base()
        save(job, "complete")
        shutil.rmtree(WORK)
        # Clear the boot guard atomically. Cleanup may be retried independently.
        completed = pending.with_name("system-complete-" + job["revision"])
        pending.rename(completed)
        system.sync_dir(completed.parent)
        system.HOLD.unlink()
        shutil.rmtree(completed, ignore_errors=True)
    except Exception as exc:
        progress.stop()
        system.PERMIT.unlink(missing_ok=True)
        if pending.exists():
            for unit in (SCANNER, SYNC):
                try:
                    run("systemctl", "stop", unit)
                except (OSError, subprocess.SubprocessError):
                    pass
            progress.show("system-recovery", animate=False)
            system.write_record(pending / "error.json", {"error": str(exc), "recovery": recovery})
        raise


def update(tag, revision, confirmed_bytes="0"):
    verify_storage()
    if WORK.exists() or system.PENDING.exists():
        raise RuntimeError(f"An interrupted update needs recovery. Check {WORK}")
    clean()
    previous = git("rev-parse", "--verify", "HEAD")
    branch = git("branch", "--show-current")
    new_tag, old_tag = fetch(tag, revision, previous)
    if active(SCANNER) != "active":
        raise RuntimeError("Scanner is not ready for update")
    verify_storage()
    state = dict(tag=tag, revision=revision, previous=previous, branch=branch,
                 new_tag=new_tag, old_tag=old_tag, wifi={})
    state["system"] = system.signed_plan(git, tag, revision, new_tag)
    state["needed"] = False
    if state["system"]:
        # A power loss during download must not leave the firmware startup
        # interlock behind. Only snapshot once all packages are verified.
        WORK.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=WORK.parent, prefix="download-") as directory:
            payload = Path(directory) / "payload"
            state["needed"] = system.stage(payload, tag)
            size = system.PACKAGE["bytes"] if state["needed"] else 0
            if str(size) != confirmed_bytes:
                raise RuntimeError("Package download differs from confirmation")
            verify_storage()
            snapshot(state)
            if state["needed"]:
                try:
                    payload.rename(WORK / "payload")
                except OSError:
                    shutil.rmtree(WORK)
                    raise
    else:
        snapshot(state)
    progress = Progress()
    try:
        install(state, progress)
        if state["needed"]:
            (WORK / "payload").rename(system.PENDING)
    except Exception as exc:
        if system.PENDING.exists():
            raise  # An interrupt raced the durable handoff. Recovery owns it.
        progress.stop()
        if state.get("needed"):
            system.HOLD.unlink(missing_ok=True)
        state["failure"] = f'{state["stage"]}: {exc}'
        errors = []
        for fn in (lambda: restore_wifi(state, rollback=True), lambda: rollback(state, progress)):
            try:
                fn()
            except Exception as error:
                errors.append(str(error))
        if errors:
            state["errors"] = errors
            save(state, "recovery required")
            try:
                if active(SCANNER) == "inactive":
                    progress.show("recovery", animate=False)
            except (OSError, subprocess.SubprocessError):
                pass  # Keep the original recovery error if systemd is unavailable.
            raise RuntimeError(f"Recovery required. Check {WORK}. {errors}") from exc
        save(state, "rolled back")
        shutil.rmtree(WORK)
        raise
    if state["needed"]:
        system.sync_dir(system.PENDING.parent)
        finish_system(progress)
    else:
        shutil.rmtree(WORK)


def interrupt(signum, frame):
    signal.signal(signum, signal.SIG_IGN)
    raise InterruptedError("Update interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    if sys.argv[1:] == ["--legacy-services"]:
        legacy_services()
    elif sys.argv[1:] == ["--recover"]:
        finish_system(Progress(), recovery=True)
    else:
        update(*sys.argv[1:])
