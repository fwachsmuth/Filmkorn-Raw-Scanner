"""Run provisioning and release tools against disposable files and command recorders."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class MaintenanceTools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls"

    def stub(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/bash\nset -eu\necho "' + name + ' $*" >> "$CALLS"\n' + body + '\n')
        path.chmod(0o755)

    def invoke(self, script, *args, **env):
        return subprocess.run(["bash", str(script), *args], cwd=self.root, capture_output=True,
                              input="\n", text=True, timeout=15,
                              env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                                   "CALLS": str(self.log), **env})

    def test_ramdisk_size_uses_linux_memory_total(self):
        helper = self.root / "create_ramdisk.sh"
        script = (ROOT / "raspi/scanner-helpers/create_ramdisk.sh").read_text()
        helper.write_text(script.replace("/proc/meminfo", "meminfo").replace(
            "/mnt/ramdisk", "ramdisk").replace("/usr/bin/mount", "mount"))
        self.stub("mountpoint", "exit 1")
        self.stub("mount", "exit 0")
        gib = 1024**2  # KiB
        for total, expected in ((928396, 384 * 1024), (gib, 384 * 1024),
                                (1889928, 1889928 - gib), (4 * gib, 3 * gib),
                                (512 * 1024, 256 * 1024), (None, 256 * 1024)):
            with self.subTest(total=total):
                (self.root / "meminfo").write_text(f"MemTotal: {total} kB\n" if total else "")
                self.log.write_text("")
                result = self.invoke(helper)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"mount -t tmpfs -o size={expected}k tmpfs ramdisk\n", self.log.read_text())

    def test_image_defers_ssh_until_first_boot_creates_host_keys(self):
        app = self.root / "home/pi/Filmkorn-Raw-Scanner/raspi"
        app.parent.mkdir(parents=True)
        app.symlink_to(ROOT / "raspi", target_is_directory=True)
        wants = self.root / "etc/systemd/system/multi-user.target.wants"
        wants.mkdir(parents=True)
        ssh = wants / "ssh.service"
        ssh.symlink_to("/usr/lib/systemd/system/ssh.service")
        capture = ROOT / "host-computer/helper/dev/pishrink/capture.sh"
        subprocess.run(["bash", "-ec", 'source "$1"; install_firstboot; install_firstboot',
                        "assemble", str(capture)], cwd=self.root, check=True)
        self.assertFalse(os.path.lexists(ssh))
        self.assertTrue((wants / "filmkorn-firstboot.service").is_file())
        self.assertTrue(os.access(self.root / "usr/local/sbin/filmkorn-firstboot.sh", os.X_OK))

    def test_first_boot_retries_ssh_and_keeps_private_key(self):
        first = self.root / "first"
        (self.root / "var/swap").parent.mkdir()
        (self.root / "var/swap").touch()
        key = self.root / "etc/ssh/ssh_host_ed25519_key"
        key.parent.mkdir(parents=True)
        script = (ROOT / "raspi/scanner-helpers/filmkorn-firstboot.sh").read_text()
        for directory in ("/var/", "/etc/", "/home/"):
            script = script.replace(directory, str(self.root) + directory)
        first.write_text(script)
        self.stub("raspi-config", "exit 1")
        self.stub("ssh-keygen", 'exit 1')
        self.stub("systemctl", 'exit 1')
        marker = self.root / "var/lib/filmkorn/firstboot.done"
        self.assertNotEqual(self.invoke(first).returncode, 0)
        self.assertFalse(marker.exists())
        self.assertNotIn("systemctl enable", self.log.read_text())
        real = shutil.which("ssh-keygen")
        subprocess.run([real, "-q", "-t", "ed25519", "-f", key, "-N", ""], check=True)
        saved = key.read_bytes()
        Path(str(key) + ".pub").unlink()
        self.stub("ssh-keygen", 'if [[ "$1" != -A ]]; then exec "' + real + '" "$@"; fi')
        self.assertNotEqual(self.invoke(first).returncode, 0)
        self.assertFalse(marker.exists())
        self.stub("systemctl", "exit 0")
        self.assertEqual(self.invoke(first).returncode, 0)
        self.assertTrue(marker.exists())
        self.assertIn("systemctl enable --now ssh", self.log.read_text())
        self.log.write_text("")
        self.assertEqual(self.invoke(first).returncode, 0)
        self.assertEqual(self.log.read_text(), "")
        self.assertEqual(key.read_bytes(), saved)
        self.assertTrue(Path(str(key) + ".pub").read_text().startswith("ssh-ed25519 "))

    def test_image_name_and_collisions(self):
        dev = self.root / "host-computer/helper/dev"
        dev.mkdir(parents=True)
        script = dev / "create-raspi-image.sh"
        shutil.copy(ROOT / "host-computer/helper/dev" / script.name, script)
        (dev / "pishrink").mkdir()
        (dev / "pishrink/capture.sh").touch()
        self.stub("git", "echo 111111111111")
        self.stub("ssh", 'cat >/dev/null; echo "$SOURCE"; echo data')
        self.stub("docker", 'if [[ "$1" == run && "$3" == -i ]]; then gzip; else [[ "$1" == build ]]; fi')
        def run(source):
            return self.invoke(script, SOURCE=source,
                               FILMKORN_SCANNER_HOST="filmkorn-scanner-0123456789abcdef.local")
        self.assertNotEqual(run("unknown").returncode, 0)
        source = "2" * 40 + " " + "3" * 64
        result = run(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        output, = (self.root / "images").glob("*222222222222.img.gz")
        original = output.read_bytes()
        self.assertNotEqual(run(source).returncode, 0)
        self.assertEqual(output.read_bytes(), original)

    def test_dev_helper_only_publishes_matched_artifacts_on_request(self):
        repo = self.root / "dev"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()
        git("init", "-q", "-b", "trial")
        git("config", "user.email", "test@example.org")
        git("config", "user.name", "Test")
        git("config", "commit.gpgsign", "false")
        git("config", "core.hooksPath", "/dev/null")
        script = repo / "raspi/dev/ino-update.sh"
        script.parent.mkdir(parents=True)
        shutil.copy(ROOT / "raspi/dev/ino-update.sh", script)
        out = repo / "scan-controller/build/arduino.avr.pro"
        out.mkdir(parents=True)
        for suffix in ("", ".with_bootloader"):
            (out / f"scan-controller.ino{suffix}.hex").write_text("old")
        git("add", ".")
        git("commit", "-qm", "source")
        origin = str(self.root / "local.git")
        git("init", "--bare", "-q", origin)
        git("remote", "add", "origin", origin)
        git("push", "-q", "origin", "trial")
        self.stub("sudo", "exit 99")
        self.stub("arduino-cli", 'for x in "" ".with_bootloader"; do echo new > "$5/scan-controller.ino$x.hex"; done')
        def publish():
            return self.invoke(script, "trial", "--publish", GIT_ALLOW_PROTOCOL="file")
        git("checkout", "-q", "--detach")
        self.assertNotEqual(publish().returncode, 0)
        git("switch", "-q", "trial")
        (repo / "unrelated").touch()
        git("add", "unrelated")
        self.assertNotEqual(publish().returncode, 0)
        self.assertFalse(self.log.exists())
        git("restore", "--staged", "unrelated")
        self.assertEqual(self.invoke(script, "trial").returncode, 0)
        self.assertEqual(git("rev-parse", "origin/trial"), git("rev-parse", "HEAD"))
        result = publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git("rev-parse", "origin/trial"), git("rev-parse", "HEAD"))
        self.assertEqual(len(git("diff", "--name-only", "HEAD~", "HEAD").splitlines()), 2)
        self.assertEqual(publish().returncode, 0)
        self.assertNotIn("sudo", self.log.read_text())

    def test_removal_follows_the_mounted_device(self):
        units = ROOT / "raspi/systemd"
        install = (units / "install_services.sh").read_text()
        rule = "99-usb-mount-largest.rules"
        self.assertIn(rule, install)
        self.assertIn("usb-mount-largest@%k.service", (units / rule).read_text())
        self.assertIn("usb-mount-largest@.service", install)
        unit = (units / "usb-mount-largest@.service").read_text()
        self.assertIn("BindsTo=dev-%i.device", unit)
        self.assertIn("ExecStop=/usr/local/sbin/mount-largest-usb.sh %I remove", unit)
        self.assertIn("/usr/local/sbin/mount-largest-usb.sh", install)
        self.assertIn('== remove', (ROOT / 'raspi/scanner-helpers/mount-largest-usb.sh').read_text())
