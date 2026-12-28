"""Exercise the 1.2 USB handoff without a physical controller or display."""

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_capture import scanner as pi


class PairingMigration(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ssh = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.paired = False
        self.drive = None
        self.events = []
        stack.enter_context(patch.multiple(pi.manage, SSH=self.ssh,
                                           legacy_pairing=lambda: None if self.paired else "old-pairing"))
        stack.enter_context(patch.multiple(
            pi, create=True, state=pi.State(), current_screen=None, ready_to_scan=False,
            last_status_screen=None, overlay_cache={}, preview_size=(640, 480), pending_overlay=None,
            no_camera=False, camera=None, shutting_down=False, sleep_mode=False, menu_mode=False,
            target_mode=False, target_validation_error=False, target_selected=0, target_stored_idx=0,
            storage_location=None, ethernet_sync_ready=False,
            power_warning_active=False, usb3_warning_active=False, _load_target_setting=lambda: 1,
            _is_paired=lambda: self.paired, _end_transport=Mock(), _roll_conflict=lambda: False,
            _apply_hdmi=self.hdmi, display=Mock(name="display"), sync_usb_resources=self.copy,
            USB_CHECKING=self.ssh / "checking", USB_FAILED=self.ssh / "failed",
            GPIO=Mock(), _translations={}, last_shutter_value=None, last_resolution_label="4K",
            current_version_label="v1.3.0", idle_since=None))
        pi.display.name = "Scanner"
        pi._load_locale("en")
        self.boot()

    def boot(self):
        pi.state = pi.State()
        pi.state.wide_output = True
        pi.state.transfer.busy = Mock(return_value=False)
        pi.current_screen = None
        pi._poll_target(1)

    def hdmi(self, overlay, panel):
        self.events.append(pi.current_screen)
        self.assertEqual(overlay.shape, (480, 640, 4))
        self.assertEqual(panel.pixels.shape, (480, 800, 4))
        self.assertTrue((pi.display.screen.call_args.args[0] == panel.pixels).all())

    def copy(self, paired, *, force=False, on_start=None):
        if on_start and self.drive is not None and (force or pi.state.pairing_drive != self.drive):
            on_start()
        return self.drive

    def test_hotplug_checks_before_copy_without_hiding_settings_or_fresh_setup(self):
        pi.USB_CHECKING.write_text("sda\n")
        pi.menu_mode = True
        pi.current_screen = "settings"
        pi._refresh_usb_resources(False)
        self.assertEqual(pi.current_screen, "settings")
        pi.menu_mode = False
        pi.show_ready_to_scan()
        self.assertEqual(pi.current_screen, "checking-filesystem")
        pi.USB_CHECKING.unlink()
        self.drive = True
        pi._refresh_usb_resources(False)
        self.assertEqual(self.events[-2:], ["pairing-copying", "pairing-ready"])
        pi.USB_CHECKING.write_text("sda\n")
        with patch.object(pi.manage, "legacy_pairing", return_value=None):
            self.boot()
            self.assertEqual(pi.current_screen, "no-host-computer-paired-yet")

    def test_startup_with_check_in_progress_waits_for_verified_usb(self):
        pi.USB_CHECKING.write_text("sda\n")
        with patch.object(pi, "_load_target_setting", return_value=0), patch.object(pi, "_TargetProbe") as probe, \
                patch.object(pi, "_usb_checked", return_value=False) as checked, \
                patch.object(pi, "_atomic_symlink"), patch.object(pi.subprocess, "run") as run:
            self.boot()
            pi.show_ready_to_scan()
            pi.showInsertFilm()
            pi.showReadyToScan()
            pi._poll_target(414)
            self.assertEqual(self.events, ["pairing-update", "checking-filesystem"])
            self.assertFalse(pi.ready_to_scan)
            self.assertIsNone(pi.idle_since)
            self.assertIsNone(pi.storage_location)
            probe.assert_not_called()
            run.assert_not_called()
            pi.USB_CHECKING.unlink()
            checked.return_value = True
            self.assertIs(pi._poll_target(415), pi.TargetOutcome.ACTIVE)
            self.assertEqual(self.events[-1], "ready-to-scan-local")

    def test_switch_to_mac_during_long_usb_probe(self):
        self.paired = True
        usb, host = Mock(target=1), Mock(target=0, available=True)
        usb.is_alive.return_value = True
        host.is_alive.return_value = False
        with patch.object(pi, "_load_target_setting", return_value=2), \
                patch.object(pi, "_TargetProbe", side_effect=[usb, host]), \
                patch.object(pi, "_atomic_symlink"), patch.object(pi.subprocess, "run"), \
                patch.object(pi.threading, "Thread"):
            pi.GPIO.input.return_value = 1
            pi._poll_target(5)
            self.assertEqual(pi.current_screen, "no-drive-connected")
            pi.USB_CHECKING.write_text("sda\n")
            pi._poll_target(6)
            self.assertEqual(pi.current_screen, "checking-filesystem")
            pi.GPIO.input.return_value = 0
            pi._poll_target(7)
            self.assertEqual(pi.current_screen, "checking-host")
            self.assertIs(pi._poll_target(8), pi.TargetOutcome.ACTIVE)
            pi._refresh_usb_resources(True)
            self.assertEqual(pi.current_screen, "ready-to-scan-net")
            self.assertEqual(pi.storage_location, 0)

    def test_paired_mac_returns_before_its_drive_during_usb_check(self):
        self.paired = True
        pi.USB_CHECKING.write_text("sda\n")
        with patch.object(pi, "_load_target_setting", return_value=2), \
                patch.object(pi._TargetProbe, "start", pi._TargetProbe.run), \
                patch.object(pi, "_read_user_and_host", return_value="user@mac.local"), \
                patch.object(pi, "_read_scan_destination", return_value="/Volumes/Film/16 mm"), \
                patch.object(pi.ethernet_recovery, "link_issue", return_value=None), \
                patch.object(pi.scan_transfer, "Destination") as destination, patch.object(pi, "_atomic_symlink"), \
                patch.object(pi.subprocess, "run") as run, patch.object(pi.threading, "Thread"), \
                self.assertLogs(level="WARNING"):
            pi.GPIO.input.return_value = 0
            destination.return_value.probe_mac.side_effect = [
                Mock(returncode=255, stderr="failed"), Mock(returncode=0, stdout="mac-drive-missing"),
                Mock(returncode=0, stdout="ready")]
            self.boot()
            self.assertEqual(pi.current_screen, "checking-host")
            pi._poll_target(2)
            self.assertEqual(pi.current_screen, "mac-unreachable")
            pi.showInsertFilm()
            pi._poll_target(4)
            self.assertEqual(pi.current_screen, "mac-unreachable")
            pi._poll_target(5)
            pi.showReadyToScan()
            self.assertEqual(pi.current_screen, "mac-drive-missing")
            self.assertFalse(pi.state._claim_storage(pi.Command.SCAN_REJECTED))
            self.assertIsNone(pi.storage_location)
            run.assert_not_called()
            pi._poll_target(7)
            self.assertIs(pi._poll_target(8), pi.TargetOutcome.ACTIVE)
            self.assertEqual(pi.current_screen, "ready-to-scan-net")
            self.assertNotIn("storage-error", self.events)
            self.assertEqual(pi.storage_location, 0)
            pi.GPIO.input.return_value = 1
            pi._poll_target(9)
            self.assertEqual(pi.current_screen, "checking-filesystem")

    def test_idle_mac_check_preserves_readiness_until_failure_then_requires_a_write(self):
        self.paired = True
        pi.storage_location = 0
        pi.state.target_failed = False
        pi.state.requested_target = 0
        pi.show_ready_to_scan()
        with patch.object(pi._TargetProbe, "start", pi._TargetProbe.run), \
                patch.object(pi, "_validate_host_target", side_effect=[None, "ethernet-no-ipv4", None]) as check, \
                patch.object(pi, "_atomic_symlink"), patch.object(pi.subprocess, "run") as run, \
                patch.object(pi.threading, "Thread"):
            pi._poll_target(1)
            check.assert_called_once_with(writable=False)
            pi._poll_target(2)
            pi._poll_target(10)
            self.assertEqual(check.call_count, 1)
            self.assertTrue(pi.ready_to_scan)
            pi._poll_target(11)
            pi._poll_target(12)
            self.assertFalse(pi.ready_to_scan)
            self.assertEqual(pi.current_screen, "ethernet-no-ipv4")
            run.assert_not_called()
            check.assert_called_with(writable=True)
            pi._poll_target(13)
            self.assertTrue(pi.ready_to_scan)
            self.assertEqual(pi.current_screen, "ready-to-scan-net")

    def test_mac_status_text_fits_both_displays_in_every_language(self):
        with patch.object(pi, "_read_scan_destination", return_value="/Volumes/Film 4TB/16 mm"):
            for locale in ("en", "de", "fr", "it", "es"):
                pi._load_locale(locale)
                pi.overlay_cache.clear()
                for page in pi.overlays.MAC_ERRORS:
                    with self.subTest(locale=locale, screen=page):
                        self.assertIn(page, pi.SCAN_BLOCKING_SCREENS)
                        with patch.object(pi.overlays, "fit", wraps=pi.overlays.fit) as lines:
                            pi.show_screen(page)
                        rendered = " ".join(pi.overlays.fit(*a, **k)[0] for a, k in lines.call_args_list)
                        for key in ("title", "description"):
                            text = pi._target_text(f"screen.{page}.{key}")
                            self.assertFalse(text.startswith("screen."))
                            self.assertEqual(rendered.count(text), 2)

    def test_manual_sleep_and_failed_usb_check_after_wake(self):
        pi.USB_CHECKING.write_text("sda\n")
        with patch.object(pi, "_load_target_setting", return_value=0), patch.object(pi, "_TargetProbe"), \
                patch.object(pi, "_usb_checked", return_value=False), patch.object(pi, "sleep"), \
                patch.object(pi.subprocess, "run", return_value=Mock(returncode=0)):
            pi.state.target_probe = Mock(target=1)
            pi.state.target_probe.is_alive.return_value = True
            pi._poll_target(2)
            pi._enter_sleep_mode()
            self.assertTrue(pi.sleep_mode)
            self.assertIs(pi._poll_target(3), pi.TargetOutcome.BUSY)
            pi._exit_sleep_mode()
            pi._poll_target(4)
            self.assertEqual(pi.current_screen, "checking-filesystem")
            pi.USB_FAILED.write_text("sda\n")
            pi.USB_CHECKING.unlink()
            pi._poll_target(5)
            self.assertEqual(pi.current_screen, "usb-check-failed")
            self.assertIsNone(pi.storage_location)

    def test_copy_failure_retry_sleep_and_restart(self):
        self.assertEqual(pi.current_screen, "pairing-update")
        with self.assertLogs(level="WARNING"):
            self.assertFalse(pi.state._claim_storage(pi.Command.SCAN_REJECTED))
        self.assertIsNone(pi.storage_location)
        self.drive = False
        pi._refresh_usb_resources(False)
        self.assertEqual(self.events[-2:], ["pairing-copying", "pairing-copy-failed"])
        self.assertFalse((self.ssh / pi.manage.PAIRING_APP).exists())
        self.drive = True
        pi._refresh_usb_resources(False)
        self.assertEqual(self.events[-2:], ["pairing-copying", "pairing-ready"])
        pi._refresh_usb_resources(False)
        pi.showInsertFilm()
        pi.showReadyToScan()
        self.assertEqual(self.events.count("pairing-ready"), 1)
        self.assertEqual(pi.current_screen, "pairing-ready")
        with patch.object(pi.subprocess, "run", return_value=Mock(returncode=0)), patch.object(pi, "sleep"):
            pi._enter_sleep_mode()
            self.assertTrue(pi.sleep_mode)
            self.drive = None
            pi._exit_sleep_mode()
        pi._poll_target(5)
        self.assertEqual(pi.current_screen, "pairing-import")
        self.boot()
        self.assertEqual(pi.current_screen, "pairing-import")
        self.assertFalse(pi.state.scanning)

    def test_existing_app_can_import_without_usb_before_normal_host_check(self):
        self.paired = True
        probe = Mock(available=True, target=0)
        probe.is_alive.return_value = False
        with patch.object(pi, "_TargetProbe", return_value=probe), patch.object(pi, "_atomic_symlink"), \
                patch.object(pi.subprocess, "run"), patch.object(pi.threading, "Thread"):
            pi._poll_target(5)
            self.assertEqual(pi.current_screen, "checking-host")
            self.assertIsNone(pi.storage_location)
            self.assertIs(pi._poll_target(6), pi.TargetOutcome.ACTIVE)
        self.assertEqual(pi.current_screen, "ready-to-scan-net")
        self.assertEqual(pi.storage_location, 0)
        self.assertTrue(pi.ethernet_sync_ready)
        self.assertFalse((self.ssh / pi.manage.PAIRING_APP).exists())

    def test_switch_to_usb_and_return_to_mac_from_switch_or_settings(self):
        self.drive = True
        with patch.object(pi, "_load_target_setting", return_value=2), patch.object(pi, "_atomic_symlink"), \
                patch.object(pi, "_usb_checked", return_value=True), patch.object(pi.subprocess, "run"):
            pi.GPIO.input.return_value = 1
            self.assertIs(pi.switch_lsyncd_config(1), pi.TargetOutcome.ACTIVE)
            self.assertEqual(pi.current_screen, "ready-to-scan-local")
            with patch.object(pi.state.transfer, "begin_scan", return_value=True):
                self.assertTrue(pi.state._claim_storage(pi.Command.SCAN_REJECTED))
            pi.GPIO.input.return_value = 0
            pi._poll_target(5)
            self.assertEqual(pi.current_screen, "pairing-ready")
        self.drive = None
        pi._refresh_usb_resources(False)
        self.assertEqual(pi.current_screen, "pairing-import")
        pi.target_mode = True
        pi.target_selected = 1
        with patch.object(pi, "_save_target_setting", return_value=True) as save, \
                patch.object(pi, "_legacy_exit"), patch.object(pi, "_validate_host_target") as check:
            pi._target_confirm()
            save.assert_called_once_with(1)
            check.assert_not_called()
        self.assertIsNone(pi.storage_location)
        self.assertTrue(pi.state.target_failed)
        self.assertEqual(pi.current_screen, "pairing-import")

    def test_menu_stays_visible_and_fresh_scanner_keeps_setup(self):
        pi.menu_mode = True
        pi.current_screen = "settings"
        self.drive = True
        pi._refresh_usb_resources(False)
        self.assertEqual(pi.current_screen, "settings")
        pi.menu_mode = False
        pi.show_ready_to_scan()
        self.assertEqual(pi.current_screen, "pairing-ready")
        with patch.object(pi.manage, "legacy_pairing", return_value=None):
            self.boot()
            pi._refresh_usb_resources(False)
            self.assertEqual(pi.current_screen, "no-host-computer-paired-yet")

    def test_all_languages_cover_both_displays(self):
        for locale in ("en", "de", "fr", "it", "es"):
            raw = json.loads((Path(pi.LOCALES_DIR) / (locale + ".json")).read_text())
            pi._load_locale(locale)
            pi.overlay_cache.clear()
            for page in pi.overlays.PAIRING_MIGRATION_SCREENS:
                with self.subTest(locale=locale, screen=page):
                    self.assertIn(page, pi.SCAN_BLOCKING_SCREENS)
                    self.assertIn(page, pi.STATUS_SCREENS)
                    with patch.object(pi.overlays, "fit", wraps=pi.overlays.fit) as lines:
                        pi.show_screen(page)
                    rendered = " ".join(pi.overlays.fit(*args, **kwargs)[0] for args, kwargs in lines.call_args_list)
                    for key in ("title", "description"):
                        text = raw[f"screen.{page}.{key}"]
                        self.assertEqual(rendered.count(text), 2)
