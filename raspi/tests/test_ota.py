"""Run full OTA transitions against two local Git repositories and a simulated Pi."""

from contextlib import ExitStack
import importlib.util
import io
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from test_capture import scanner

releases = scanner.releases

spec = importlib.util.spec_from_file_location(
    "ota", Path(__file__).resolve().parents[1] / "ota-updating/install.py")
ota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ota)


class Upgrade(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.origin = root / "origin"
        self.origin.mkdir()
        self.tag = "v1.3.0"
        self.git("init", "-b", "scanner", origin=True)
        for key, value in (("user.name", "Operator"), ("user.email", "test@example.org"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            self.git("config", key, value, origin=True)
        (self.origin / "raspi/systemd").mkdir(parents=True)
        (self.origin / "raspi/controller_firmware.py").touch()
        (self.origin / "raspi/systemd/storage-guard.sh").touch()
        (self.origin / "raspi/systemd" / ota.SCANNER).write_text("Type=notify\n")
        self.before = self.commit("previous")
        self.git("clone", "-q", ".", str(self.repo), origin=True)
        self.cmdline = root / "cmdline.txt"
        self.original = b"console=tty1 root=PARTUUID=abc12345-02 rootwait\n"
        self.cmdline.write_bytes(self.original)
        self.config = root / "config.txt"
        self.original_config = b"camera_auto_detect=1\n[cm4]\notg_mode=1\n[all]\n"
        self.config.write_bytes(self.original_config)
        self.backups = root / "backups"
        (self.origin / ota.HOOKS).mkdir()
        shutil.copy(Path(ota.__file__).with_name("boot_settings.py"), self.origin / ota.HOOKS)
        self.after = self.commit("target")
        self.git("tag", "-a", self.tag, "-m", "annotated", origin=True)
        self.service = root / "services/old.service"
        self.service.parent.mkdir()
        self.service.write_text("before")
        self.extra = root / "services/new.service"
        self.services = {ota.SCANNER: "active", ota.SYNC: "active",
                         ota.WIFI[0]: "active", ota.WIFI[1]: "inactive"}
        self.wifi = dict(zip(ota.WIFI, ("enabled", "disabled")))
        self.firmware = self.before
        self.actions = []
        self.failures = set()
        self.pending = False
        self.health_reads = 0
        self.running = dict(ActiveState="active", Type="notify", NRestarts="0", InvocationID="new")
        stack.enter_context(patch.multiple(
            ota, WORK=root / "recovery", HOOKS=self.repo / ota.HOOKS, git=self.git, run=self.run_command,
            output=self.output, installed_files=lambda: [self.service, self.extra],
            verify_storage=self.storage, wifi_state=self.wifi.get))
        stack.enter_context(patch.object(ota.time, "sleep"))
        self.progress = stack.enter_context(patch.object(ota, "Progress")).return_value
        self.progress.show.side_effect = self.show_progress
        self.log = stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))

    def show_progress(self, stage, *, animate=True):
        self.assertEqual(self.services[ota.SCANNER], "inactive")
        self.assertEqual(animate, stage in ("prepare", "controller", "services"))
        self.step("display " + stage)

    def git(self, *args, origin=False):
        if "fetch" in args:
            self.step("fetch")
        if "checkout" in args:
            self.step("checkout" if "--detach" in args else "revert")
        repo = self.origin if origin else self.repo
        return subprocess.run(["git", *args], text=True, capture_output=True,
                              cwd=repo, check=True).stdout.strip()

    def commit(self, label):
        (self.origin / "version").write_text(label)
        self.git("add", ".", origin=True)
        self.git("commit", "-m", label, origin=True)
        return self.git("rev-parse", "HEAD", origin=True)

    def storage(self):
        self.step("storage")
        if self.pending:
            raise ValueError("Frames waiting")

    def step(self, name):
        self.actions.append(name)
        if name in self.failures:
            self.failures.remove(name)
            raise RuntimeError(name)

    def run_command(self, command, *args, **kwargs):
        if command == "cp":
            shutil.copyfile(args[-2], args[-1])
        elif command == "bash":
            self.assertEqual(kwargs["pass_fds"], (9,))
            name = Path(args[0]).stem
            if name == "install_services":
                self.assertEqual("--defer-boot" in args, (ota.HOOKS / "boot_settings.py").is_file())
                self.service.write_text("after")
                self.extra.touch()
            else:
                self.assertEqual(kwargs["env"]["FILMKORN_UPDATE_DISPLAY"], "1")
            self.step(name)
        elif command == "python3" and args[-1] == ota.HOOKS / "boot_settings.py":
            self.step("boot settings")
            self.assertEqual(self.health_reads, 6)
            runpy.run_path(str(args[-1]))["configure"](self.cmdline.parent, self.backups)
        elif command == "python3":
            self.firmware = self.git("rev-parse", "HEAD")
            self.step("flash" if self.firmware == self.after else "restore firmware")
        elif command == "systemctl":
            action, unit = args[0], args[-1]
            if unit in ota.WIFI:
                if action == "disable":
                    self.wifi[unit] = "disabled"
                    self.services[unit] = "inactive"
                elif action == "enable":
                    self.wifi[unit] = "enabled"
                elif action in ("mask", "unmask"):
                    self.assertIn("--runtime", args)
                    self.wifi[unit] = "masked-runtime" if action == "mask" else "disabled"
                elif action == "start":
                    self.services[unit] = "active"
                self.step(action + " " + unit)
            elif unit == ota.SCANNER:
                self.step(action)
                self.services[unit] = "inactive" if action == "stop" else "active"
            else:
                self.step(action)
        elif command == "udevadm":
            self.step("reload")
        else:
            raise AssertionError(command)

    def output(self, command, *args):
        self.assertEqual(command, "systemctl")
        if "--value" in args:
            return self.services[args[-1]]
        self.health_reads += 1
        if self.health_reads == 4 and "delayed" in self.failures:
            self.actions.append("delayed")
            return "Type=notify\nActiveState=active\nInvocationID=changed\nNRestarts=1"
        return "\n".join(f"{key}={value}" for key, value in self.running.items())

    def assert_restored(self):
        self.assertEqual(self.git("rev-parse", "HEAD"), self.before)
        self.assertEqual(self.git("branch", "--show-current"), "scanner")
        self.assertEqual(self.firmware, self.before)
        self.assertEqual(self.service.read_text(), "before")
        self.assertFalse(self.extra.exists())
        self.assertEqual(self.services[ota.SCANNER], "active")
        self.assertEqual(self.wifi, dict(zip(ota.WIFI, ("enabled", "disabled"))))
        self.assertEqual(self.services[ota.WIFI[0]], "active")
        self.assertEqual(self.cmdline.read_bytes(), self.original)
        self.assertEqual(self.config.read_bytes(), self.original_config)
        self.assertFalse(self.backups.exists())
        self.assertFalse(ota.WORK.exists())

    def test_version_label_falls_back_to_short_revision_only_without_a_tag(self):
        self.assertIsNone(releases.current_tag(self.repo))
        self.assertEqual(releases.version_label(self.repo), self.git("rev-parse", "--short", "HEAD"))
        self.assertEqual(releases.current_tag(self.origin), self.tag)
        self.assertEqual(releases.version_label(self.origin), self.tag)

    def test_remote_versions_keep_git_order_and_leave_local_tags_untouched(self):
        for tag in ("v1.10.0-beta", "1.4.0", "v1.2.0", "other"):
            self.git("tag", tag, self.before, origin=True)
        public = (releases.Release("v1.2.0", self.before), releases.Release(self.tag, self.after),
                  releases.Release("v1.10.0-beta", self.before))
        with patch.object(releases, "_has_dev_keys", return_value=False):
            self.assertEqual(releases.list_tags(self.repo, remote=True), public)
        with patch.object(releases, "_has_dev_keys", return_value=True):
            self.assertEqual(releases.list_tags(self.repo, remote=True),
                             (releases.Release("1.4.0", self.before), *public))
        self.assertEqual(self.git("tag", "--list"), "")

    def test_announcement_requires_two_tags_on_one_commit_and_reads_the_tag_object(self):
        notices = scanner.update_notice
        marker = "notify-" + self.tag
        with patch.object(notices, "PUBLIC_URL", str(self.origin)), patch.object(notices, "urlopen") as get:
            self.assertIsNone(notices.latest(self.repo, (1, 2, 0)))
            self.git("tag", "-a", marker, self.before, "-m", "Wrong commit", origin=True)
            self.assertIsNone(notices.latest(self.repo, (1, 2, 0)))
            get.assert_not_called()
            changes = ("Faster Wi-Fi reconnection", "Improved film-end detection",
                       "More accurate automatic exposure")
            message = "\n".join("- " + change for change in changes)
            self.git("tag", "-fa", marker, self.tag + "^{commit}", "-m", message, origin=True)
            sha = self.git("rev-parse", marker, origin=True)
            annotation = self.git("tag", "-l", marker, "--format=%(contents)", origin=True)
            get.return_value.__enter__.return_value.read.return_value = json.dumps(
                dict(sha=sha, tag=marker, message=annotation)).encode()
            result = notices.latest(self.repo, (1, 2, 0))
            self.assertEqual(result.release, releases.Release(self.tag, self.after))
            self.assertEqual(result.notes, changes)
            get.assert_called_once_with(f"https://api.github.com/repos/{notices.REPOSITORY}/git/tags/{sha}",
                                        timeout=5)
            self.assertIsNone(notices.latest(self.repo, (1, 3, 0)))
            self.assertEqual(releases.version_label(self.origin), self.tag)
            self.assertEqual(releases.current_tag(self.origin), self.tag)
            self.assertEqual(releases.list_tags(self.repo, remote=True), (result.release,))
            self.assertEqual(self.git("tag", "--list"), "")
            self.git("tag", "-d", marker, origin=True)
            self.assertIsNone(notices.latest(self.repo, (1, 2, 0)))

    def test_highest_announced_stable_version_wins_even_with_later_unannounced_tags(self):
        notices = scanner.update_notice
        for tag in ("v1.9.0", "v1.10.0", "v1.11.0-beta", "1.12.0", "dng-tool-v2.0.0"):
            self.git("tag", tag, origin=True)
            self.git("tag", "notify-" + tag, origin=True)
        self.git("tag", "v1.11.0", origin=True)
        with patch.object(notices, "PUBLIC_URL", str(self.origin)), patch.object(notices, "urlopen") as get:
            self.assertEqual(notices.latest(self.repo, (1, 3, 0)),
                             notices.Notice("v1.10.0", self.after, ""))
            self.assertIsNone(notices.latest(self.repo, (1, 10, 0)))
            get.assert_not_called()

    def test_choice_reaches_verified_checkout(self):
        with patch.object(releases, "_has_dev_keys", return_value=False), \
                patch.multiple(scanner, create=True, repo_root=self.repo,
                               update_process=None, update_in_progress=False, update_mode=True,
                               update_dialog=scanner.UpdateDialog(), shutting_down=False, sleep_mode=False,
                               state=scanner.State(),
                               _show_update_selection=MagicMock(), show_update_screen=MagicMock(),
                               _update_ready=lambda: True):
            scanner.update_dialog.set_tags(releases.list_tags(self.repo, remote=True))
            scanner._update_confirm()
            scanner._move_update_selection(1)
            scanner._update_confirm()
            with patch.object(scanner.subprocess, "Popen") as launch, \
                    patch.object(scanner.time, "monotonic", return_value=scanner.update_dialog.deadline):
                scanner._poll_update()
            release = launch.call_args.args[0][-2:]
            self.assertEqual(release, [self.tag, self.after])
            ota.update(*release)
            self.assertEqual(releases.list_tags(self.repo)[0], releases.Release(*release))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.after)
        self.assertEqual(self.firmware, self.after)
        self.assertEqual(self.cmdline.read_bytes(), self.original.rstrip() + b" systemd.show_status=false\n")
        self.assertEqual(self.config.read_bytes(), b"camera_auto_detect=1\n[cm4]\notg_mode=1\n"
                                                   b"camera_auto_detect=0\ndtoverlay=imx477\n[all]\n")
        for name, original in (("cmdline", self.original), ("config", self.original_config)):
            backup, = self.backups.glob(name + ".*.bak")
            self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.service.read_text(), "after")
        steps = ["stop", "display prepare", "checkout", "preflight", "display controller", "flash",
                 "postflight", "display services", "install_services", "display startup", "start"]
        self.assertEqual([action for action in self.actions if action in steps], steps)
        self.assertEqual(self.health_reads, 6)
        self.assertEqual(set(self.wifi.values()), {"disabled"})
        self.assertFalse(ota.WORK.exists())

    def test_update_to_a_release_without_boot_settings(self):
        self.git("tag", "v1.2.9", self.before, origin=True)
        ota.update("v1.2.9", self.before)
        self.assertEqual(self.cmdline.read_bytes(), self.original)
        self.assertEqual(self.config.read_bytes(), self.original_config)
        self.assertNotIn("boot settings", self.actions)

    def test_moved_deleted_dirty_and_pending_refused_before_stop(self):
        self.git("tag", "-f", self.tag, self.before, origin=True)
        with self.assertRaises(RuntimeError):
            ota.update(self.tag, self.after)
        self.git("tag", "-d", self.tag, origin=True)
        with self.assertRaises(subprocess.CalledProcessError):
            ota.update(self.tag, self.after)
        (self.repo / "version").write_text("keep")
        with self.assertRaises(RuntimeError):
            ota.update(self.tag, self.after)
        self.pending = True
        with self.assertRaises(ValueError):
            ota.update(self.tag, self.after)
        self.assertEqual((self.repo / "version").read_text(), "keep")
        self.assertNotIn("stop", self.actions)
        self.assert_restored()

    def test_failures_restore_matching_software_services_and_firmware(self):
        cases = {"fetch": "stop", "stop": "checkout", "checkout": "preflight",
                 "preflight": "flash", "flash": "postflight", "postflight": "install_services",
                 "install_services": "delayed", "start": "delayed", "delayed": "complete"}
        for failure, forbidden in cases.items():
            with self.subTest(failure=failure):
                self.actions.clear()
                self.health_reads = 0
                self.failures = {failure}
                with self.assertRaisesRegex(RuntimeError, failure if failure != "delayed" else "startup"):
                    ota.update(self.tag, self.after)
                self.assertIn(failure, self.actions)
                self.assertNotIn(forbidden, self.actions)
                if failure in ("fetch", "stop"):
                    self.assertFalse(any(action.startswith("display ") for action in self.actions))
                else:
                    self.assertIn("start", self.actions[self.actions.index("display rollback") + 1:])
                self.assert_restored()

    def test_failed_restore_leaves_persistent_recovery_record_and_stops(self):
        self.failures = {"install_services", "revert"}
        with self.assertRaisesRegex(RuntimeError, "Recovery required"):
            ota.update(self.tag, self.after)
        record = json.loads((ota.WORK / "status.json").read_text())
        self.assertEqual(record["stage"], "recovery required")
        self.assertEqual(self.actions[-1], "display recovery")
        self.assertIn("services", record["failure"])
        self.assertEqual(record["previous"], self.before)
        self.assertNotIn("start", self.actions)
        with self.assertRaisesRegex(RuntimeError, "recovery"):
            ota.update(self.tag, self.after)

    def test_preexisting_masks_and_absent_services_are_untouched(self):
        self.wifi.update(zip(ota.WIFI, ("masked", "not-found")))
        ota.update(self.tag, self.after)
        self.assertFalse(any(action.startswith(("unmask", "disable", "mask")) for action in self.actions))


class ServiceStates(unittest.TestCase):
    def test_disabled_and_masked_are_valid_even_with_nonzero_exit(self):
        with patch.object(ota.subprocess, "run") as call:
            for value in ("disabled", "masked", "not-found"):
                call.return_value = subprocess.CompletedProcess("is-enabled", 1, value + "\n")
                self.assertEqual(ota.wifi_state("hostapd"), value)
            call.return_value = subprocess.CompletedProcess("is-enabled", 1, "")
            with patch.object(ota, "output", return_value="not-found"):
                self.assertEqual(ota.wifi_state("hostapd"), "not-found")
            with patch.object(ota, "output", return_value="error"), self.assertRaises(RuntimeError):
                ota.wifi_state("hostapd")
