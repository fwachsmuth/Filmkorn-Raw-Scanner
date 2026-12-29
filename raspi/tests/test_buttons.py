"""Drive the sketch and scanner.loop together, with no camera or controller attached."""

import errno
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import MagicMock, call, patch

import numpy as np

from test_capture import scanner as pi
from test_transport import ControllerFixture

enter_pairing = pi._enter_pairing_mode


class Board:
    def __init__(self, binary):
        self.process = subprocess.Popen([binary, "paired"], text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.fault = None
        self.bad_status = False
        self.last = None

    def close(self):
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait(timeout=3)

    def transfer(self, *args):
        print(*args, file=self.process.stdin, flush=True)
        self.mode, self.row, self.motor, self.command, self.ticks, self.steps, *data = map(
            int, self.process.stdout.readline().split())
        return data

    def read_i2c_block_data(self, address, register, size):
        reply = self.transfer(-size, register)
        if self.bad_status and register == 147:
            reply[9] ^= 1
        return reply

    def write_i2c_block_data(self, address, register, data):
        self.last = (len(data) + 1, register, *data)
        if self.fault != "lost":
            self.transfer(*self.last)
        if self.fault:
            raise OSError(errno.EIO, self.fault)

    def write_byte(self, address, register):
        self.write_i2c_block_data(address, register, [])

    def film(self, present, samples=1):
        for _ in range(samples):
            self.transfer(0, -1, int(present))

    def finish_step(self):
        self.transfer(0, -2, 80)  # Eye pulse after 80 ms.

    def key(self, name, *, hold=False):
        a, b = {"up": (50, 0), "back": (140, 0), "down": (0, 310), "ok": (0, 140),
                "scan": (0, 50), "zoom": (310, 0),
                "stop": (0, 1023), "lamp": (1023, 0), "release": (0, 0)}[name]
        self.transfer(0, a, b)
        if not hold:
            self.transfer(0, 0, 0)


class Buttons(ControllerFixture):
    def setUp(self):
        self.patch(pi, create=True, arduino_i2c_address=42, arduino=None, camera=MagicMock(),
                   controls=MagicMock(), Transform=MagicMock(), PanelPreview=lambda: MagicMock(wide=False),
                   no_camera=False, state=pi.State(), display=pi.monitor.Monitor(),
                   _check_pairing_file_mtimes=MagicMock(), GPIO=MagicMock(),
                   current_screen="insert-film", idle_since=None, sleep_mode=False,
                   last_sleep_button_state=1, last_sleep_button_change=0,
                   sleep_button_armed=True, last_sleep_toggle=0,
                   last_status_screen=None, ready_to_scan=False,
                   overlay_cache={}, overlay_supported=True, pending_overlay=None, overlay_ready=True,
                   overlay_retry_count=0, preview_started=True, camera_running=True, storage_location=0,
                   preview_size=(640, 480), shutter_speed=None, last_shutter_value=None,
                   _load_board_rev=lambda: "F", _load_awb_setting=lambda: 0, _load_target_setting=lambda: 0,
                   _load_motor_calib=lambda: 100, _load_filmend_setting=lambda: 0, _load_wifi_networks=lambda: [],
                   preview_zoom=0, raw_preview=None,
                   filmend_stored_idx=0, awb_stored_idx=0, target_stored_idx=0, sleep=MagicMock(),
                   menu_selected=0, remote_panel=None, MENU_ITEMS=pi.MENU_GROUPS[pi.Page.MAIN],
                   menu_mode=False, unpair_mode=False, active_setting=None,
                   wifi_mode=False, update_mode=False, update_dialog=pi.UpdateDialog(), pairing_mode=False,
                   target_mode=False, target_validation_error=False, usb3_warning_active=False,
                   power_warning_active=False, last_usb_speed_check=0, usb_speed_warning_logged=False,
                   last_usb_power_check=0, usb_power_warning_logged=False,
                   default_scaler_crop=None,
                   RemotePanel=MagicMock(), _enter_pairing_mode=self.pairing)
        self.patch(pi.state.transfer, busy=lambda root: False)
        self.patch(pi.releases, current_tag=lambda repo: "v1",
                   list_tags=lambda repo, **kwargs: (pi.releases.Release("v2", "2" * 40),))
        self.patch(pi.subprocess, run=MagicMock(return_value=MagicMock(returncode=0)))
        pi.camera.camera_properties = {"ScalerCropMaximum": (0, 0, *pi.FULL_RESOLUTION)}
        pi.camera.capture_metadata.return_value.get_result.return_value = {"ScalerCrop": (0, 0, *pi.FULL_RESOLUTION)}
        self.private = np.full((480, 640, 4), 35, dtype=np.uint8)
        pi.RemotePanel.return_value.render.return_value = self.private
        self.patch(errno, create=True, EREMOTEIO=121)
        self.patch(pi.threading, Thread=MagicMock(), Timer=MagicMock())
        self.patch(pi.time, sleep=MagicMock())
        pi.display.controls.enabled = True
        self.boot()

    def pairing(self):
        pi.pairing_mode = True
        pi.show_update_screen(["test password"])

    def patch(self, obj, **kwargs):
        p = patch.multiple(obj, **kwargs)
        p.start()
        self.addCleanup(p.stop)

    def reset_board(self):
        self.board = pi.arduino = Board(self.binary)
        self.addCleanup(self.board.close)

    def boot(self):
        self.reset_board()
        for _ in range(5):
            self.board.key("release")
            pi.loop()

    def press(self, name):
        self.board.key(name)
        pi.loop()

    def settings(self, row=0, child=None):
        self.remote("settings")
        for _ in range(row):
            self.press("down")
        self.main(row)
        if child is not None:
            self.press("ok")
            for _ in range(child):
                self.press("down")
            self.group({3: pi.Page.TRANSPORT, 4: pi.Page.MAINTENANCE, 5: pi.Page.CONNECTIONS}[row], child)

    def group(self, page, row):
        self.assertEqual((pi.current_screen, pi.menu_selected), (pi.GROUP_PAGES[page], row))
        self.assertEqual((self.board.mode, self.board.row, self.board.motor), (page, row, 0))
        self.assertEqual(pi.state.displayed_panel, (page, row))
        self.assertEqual(pi._read_panel_status().event, 0)

    def main(self, row):
        self.assertEqual((pi.current_screen, pi.menu_selected, pi.display.mode), ("menu", row, "Menu"))
        self.assertEqual((self.board.mode, self.board.row, self.board.motor), (1, row, 0))

    def remote(self, button):
        display = pi.display
        controls = display.controls
        self.assertTrue(controls.press(button, controls.ticket(display.context), display.context))
        self.assertTrue(pi._send_remote_button())
        self.press("release")

    def idle(self):
        self.assertFalse(pi._menu_active())
        self.assertEqual(pi.display.mode, "Status")
        self.assertEqual((self.board.mode, self.board.motor), (0, 0))

    def test_rename_refreshes_the_slide_used_for_shutter_changes(self):
        pi.show_screen("insert-film")
        previous = pi.display.overlay
        with patch.object(pi.manage, "display_name", return_value="Bauer P8"):
            pi._refresh_display_name()
        renamed = pi.display.overlay
        self.assertFalse(np.array_equal(previous[:70], renamed[:70]))
        np.testing.assert_array_equal(previous[70:426], renamed[70:426])
        pi.update_shutter_overlay(1000)
        np.testing.assert_array_equal(renamed[:426], pi.display.overlay[:426])

    def test_main_menu_fits_each_language_without_scrolling(self):
        self.patch(pi, _translations={}, current_locale="en", _backup_incomplete=False)
        output = pi.state.wide_output = MagicMock()
        for language, _ in pi.LOCALE_OPTIONS:
            with self.subTest(language=language):
                pi._load_locale(language)
                self.settings()
                first = pi.display.overlay
                self.assertEqual(len(pi.MENU_ITEMS), 7)
                for row, y in enumerate((100, 144, 188, 246, 290, 348, 392)):
                    if row:
                        self.press("down")
                    self.main(row)
                    frame = pi.display.overlay
                    self.assertIs(frame, output.show_panel.call_args.args[0])
                    self.assertEqual(frame.shape, (480, 800, 4))
                    self.assertEqual(tuple(frame[y, 34, :3]), (213, 27, 42))
                    self.assertTrue(first[y-14:y+14, 48:320, 0].max() > 200)
                    np.testing.assert_array_equal(first[426:], frame[426:])
                self.press("back")
                self.idle()

    def test_settings_keep_saved_value_while_moving(self):
        self.patch(pi, _translations={}, current_locale="en")
        pi._load_locale("en")
        buttons = {2: pi._("btn.back"), 3: pi._("btn.up"), 5: pi._("btn.down"), 6: pi._("btn.ok")}
        pages = (
            (2, "locale", pi.Page.LOCALE, "Français", "English"),
            (3, "filmend", pi.Page.FILMEND, pi._(pi.FILMEND_OPTIONS[-1][0]),
             pi._(pi.FILMEND_OPTIONS[0][0])),
            (1, "awb", pi.Page.AWB, pi._("awb.off"), pi._("awb.on")),
            (0, "target", pi.Page.TARGET, "Target switch", "USB drive"),
        )
        with patch.object(pi.overlays, "menu", wraps=pi.overlays.menu) as draw:
            for row, name, page, last, saved in pages:
                with self.subTest(page=name):
                    self.settings(row, 0 if row == 3 else None)
                    self.press("ok")
                    self.assertEqual(draw.call_args.kwargs["selected"], 0)
                    draw.reset_mock()
                    pi.camera.set_overlay.reset_mock()
                    self.press("up")
                    self.assertEqual([c.kwargs["size"] for c in draw.call_args_list],
                                     [pi.overlays.CAMERA_SIZE, pi.overlays.PANEL_SIZE])
                    pi.camera.set_overlay.assert_called_once()
                    self.assertEqual((pi.current_screen, self.board.mode, self.board.row), (name, page, 0 if row == 3 else row))
                    title, labels = draw.call_args.args
                    self.assertEqual(title, pi._(f"{name}.title"))
                    self.assertEqual(labels[-1], last)
                    self.assertEqual(labels[draw.call_args.kwargs["checked"]], saved)
                    self.assertEqual(draw.call_args.kwargs["selected"], len(labels) - 1)
                    self.assertEqual(draw.call_args.kwargs["button_labels"], buttons)
                    self.press("down")
                    self.assertEqual(draw.call_args.kwargs["selected"], 0)
                    self.press("back")
                    if row == 3:
                        self.group(pi.Page.TRANSPORT, 0)
                        self.press("back")
                    self.main(row)
                    self.press("back")
                    self.idle()

    def test_settings_wrap_and_restore_main_row(self):
        self.patch(pi, _backup_incomplete=True)
        with patch.object(pi.overlays, "menu", wraps=pi.overlays.menu) as draw:
            self.settings()
            self.press("up")
            self.main(6)
            self.assertEqual(draw.call_args.kwargs["selected"], 6)
            self.assertEqual(draw.call_args.kwargs["note"], pi._("settings.backup-error"))
            self.press("down")
            self.main(0)
            self.assertEqual(draw.call_args.kwargs["selected"], 0)
            self.press("ok")
            self.press("back")
            self.main(0)
            self.assertEqual(draw.call_args.kwargs["selected"], 0)

    def test_setting_save_failure_can_be_retried(self):
        for row, method, value in ((2, "_save_locale_setting", "de"), (3, "_save_filmend_setting", 1),
                                   (1, "_save_awb_setting", 1)):
            with self.subTest(row=row), patch.object(pi, method, side_effect=[False, True]) as save, \
                    patch.object(pi, "current_locale", "en"), patch.object(pi, "_load_locale"):
                self.settings(row, 0 if row == 3 else None)
                self.press("ok")
                self.press("down")
                page = self.board.mode
                self.press("ok")
                save.assert_called_once_with(value)
                self.assertEqual(self.board.mode, page)
                self.press("ok")
                save.assert_called_with(value)
                self.assertEqual(save.call_count, 2)
                if row == 3:
                    # Reconfiguring the sensor requests fresh pot and board values.
                    for _ in range(2):
                        self.press("release")
                    self.group(pi.Page.TRANSPORT, 0)
                    self.press("back")
                self.main(row)
                self.press("back")
                self.idle()

    def test_reset_back_or_no(self):
        self.settings(4, 2)
        for key in ("back", "ok"):
            self.press("ok")
            self.assertTrue(pi.unpair_mode)
            self.press(key)
            self.group(pi.Page.MAINTENANCE, 2)
        self.press("ok")
        self.assertTrue(pi.unpair_mode)
        self.assertEqual(self.board.motor, 0)
        self.press("stop")
        self.idle()

    def test_wifi_stop(self):
        self.settings(5, 1)
        self.press("ok")
        self.assertTrue(pi.wifi_mode)
        self.press("stop")
        self.idle()

    def test_update_back_twice(self):
        self.settings(4, 0)
        self.press("ok")
        self.press("ok")
        self.assertEqual(pi.update_dialog.confirmation, 0)
        self.press("back")
        self.assertTrue(pi.update_mode)
        self.assertIsNone(pi.update_dialog.confirmation)
        self.assertEqual(self.board.mode, 2)
        self.press("back")
        self.group(pi.Page.MAINTENANCE, 0)

    def test_update_stop(self):
        self.settings(4, 0)
        self.press("ok")
        self.press("ok")
        self.assertEqual(pi.update_dialog.confirmation, 0)
        self.press("stop")
        self.idle()

    def test_highlight_reuses_labels_without_changing_published_pixels(self):
        def draw(row):
            return pi.overlays.menu("Settings", ["English", "Deutsch"], size=pi.preview_size,
                                    selected=row, button_labels=pi._menu_buttons())
        first = draw(0)
        published = first.copy()
        second = draw(1)
        misses = pi.overlays._label_mask.cache_info().misses
        restored = draw(0)
        self.assertEqual(pi.overlays._label_mask.cache_info().misses, misses)
        self.assertFalse(np.array_equal(first, second))
        np.testing.assert_array_equal(first, published)
        np.testing.assert_array_equal(restored, published)

    def test_fast_settings_wait_for_each_displayed_selection(self):
        self.settings()
        service = pi.ServiceCycle()
        self.patch(pi, _poll_sleep_button=lambda now: False, _check_usb_power_warning=MagicMock())
        for key, page, row in (("down", pi.Page.MAIN, 1), ("up", pi.Page.MAIN, 0),
                               ("ok", pi.Page.TARGET, 0), ("down", pi.Page.TARGET, 0),
                               ("up", pi.Page.TARGET, 0), ("back", pi.Page.MAIN, 0)):
            pi.camera.set_overlay.reset_mock()
            self.board.key(key)
            self.assertTrue(service.step(.1))
            self.assertLessEqual(pi.time.sleep.call_args.args[0], .025)
            pi.camera.set_overlay.assert_called_once()
            panel = pi._read_panel_status()
            self.assertEqual((panel.page, panel.row, panel.event), (page, row, 0))
            self.assertEqual(pi.state.displayed_panel, (page, row))
            self.assertTrue(pi.display.controls.ready)
        self.board.key("stop")
        self.assertTrue(service.step(.1))
        self.idle()
        self.assertEqual(pi.time.sleep.call_args.args[0], .1)

    def test_two_arrows_before_poll(self):
        self.settings()
        self.board.key("down")
        self.press("down")
        self.main(2)
        self.remote("back")
        self.remote("back")
        self.remote("back")
        self.main(6)
        self.press("down")
        self.main(0)

    def test_film_contents_short_roll_stops_the_controller_without_an_extra_step(self):
        self.patch(pi, _translations={}, current_locale="en", _save_filmend_setting=MagicMock(return_value=True))
        pi.state.roll.first_stop_frame = pi.EMPTY_GATE_FRAMES  # --test-film-contents
        pi._load_locale("en")
        self.settings(3, 0)
        self.press("ok")
        with patch.object(pi.overlays, "menu", wraps=pi.overlays.menu) as draw:
            self.press("up")
            self.assertEqual(pi.active_setting.labels[3], "Blank frame detection (experimental)")
            self.assertEqual(draw.call_args.kwargs["note"],
                             "The scan stops if the gate looks empty for 50 consecutive frames. Automatic FFC is off.")
        self.press("ok")
        pi._save_filmend_setting.assert_called_once_with(3)
        for _ in range(2):
            self.press("release")
        self.group(pi.Page.TRANSPORT, 0)
        self.press("back")
        self.press("back")
        self.idle()
        self.assertEqual(pi._read_transport_status().mode, 2)

        with tempfile.TemporaryDirectory() as queue:
            raw = np.full((16, 32), 4095, dtype="<u2").view("u1")

            def encode(request, size, measure):
                return b"frame", measure(raw, {"size": (32, 16)})

            self.patch(pi.scan_dng, encode_and_measure=encode)
            self.patch(pi, RAW_DIRS_PATH=queue, _roll_conflict=lambda: False,
                       check_available_disk_space=lambda: True, _capture_settled=MagicMock(),
                       update_fps_overlay=MagicMock())
            self.patch(pi.state, _prepare_roll_camera=lambda: True, _claim_storage=lambda reject: True,
                       set_raws_path=MagicMock())
            pi.state.roll.path_pattern = str(Path(queue) / "{:08d}.dng")
            self.board.film(False)
            self.press("scan")
            for frame in range(1, 51):
                self.assertTrue(pi.state.scanning)
                self.board.key("release")
                self.board.finish_step()
                pi.loop()
                self.assertTrue((Path(queue) / f"{frame:08d}.dng").is_file())
            self.assertFalse(pi.state.scanning)
            self.board.key("release")
            status = pi._read_transport_status()
            self.assertFalse(status.scanning or status.lit or status.stopping or status.fault)
            self.assertEqual(self.board.steps, 50)

    def test_group_back_and_wrap_restore_the_exact_row(self):
        for row, page, last in ((3, pi.Page.TRANSPORT, 1), (4, pi.Page.MAINTENANCE, 2),
                                (5, pi.Page.CONNECTIONS, 2)):
            with self.subTest(page=page):
                self.settings(row)
                self.press("ok")
                self.group(page, 0)
                self.press("up")
                self.group(page, last)
                self.press("down")
                self.group(page, 0)
                self.press("back")
                self.main(row)
                self.press("stop")
                self.idle()

    def test_remote_shortcut_and_two_backs(self):
        self.settings()
        self.press("up")
        self.main(6)
        self.press("ok")
        self.assertEqual(self.board.mode, pi.Page.REMOTE)
        self.assertIsNone(pi.display.overlay)
        self.press("back")
        self.main(6)
        self.press("back")
        self.idle()

    def test_calibration_defaults_to_cancel_every_visit(self):
        self.settings(3, 1)
        with patch.object(pi, "_save_motor_calib") as save:
            for leave in ("ok", "back", "stop"):
                self.press("ok")
                self.group(pi.Page.CALIBRATE, 0)
                if leave != "ok":
                    self.press("down")
                    self.group(pi.Page.CALIBRATE, 1)
                self.press(leave)
                if leave != "stop":
                    self.group(pi.Page.TRANSPORT, 1)
                else:
                    self.idle()
                save.assert_not_called()

    def test_local_actions_are_blocked_by_both_pi_and_controller(self):
        for path in ((6,), (5, 0), (5, 1), (4, 0), (4, 2), (3, 1)):
            with self.subTest(path=path):
                self.settings(*path)
                for confirm in range(2 if path == (3, 1) else 1):
                    if confirm:
                        self.press("ok")
                        self.press("down")
                        self.group(pi.Page.CALIBRATE, 1)
                    self.assertTrue(pi.display.controls.local_only)
                    controls, context = pi.display.controls, pi.display.context
                    self.assertFalse(controls.press("forward", controls.ticket(context), context))
                    before = pi._read_panel_status()
                    self.board.write_i2c_block_data(42, 140, [71, 184])  # Direct remote OK
                    self.press("release")
                    self.assertEqual(pi._read_panel_status(), before)
                    self.assertEqual(self.board.motor, 0)
                self.press("stop")
                self.idle()

    def test_log_export_returns_to_maintenance(self):
        self.settings(4, 1)
        with patch.object(pi, "_export_logs") as export:
            self.remote("forward")
            export.assert_called_once()
        self.group(pi.Page.MAINTENANCE, 1)
        self.press("back")
        self.main(4)

    def test_group_change_must_reach_hdmi_before_ok(self):
        self.settings(3)
        with patch.object(pi.overlays, "menu", return_value=None):
            self.press("ok")
        self.assertFalse(pi.display.controls.ready)
        self.assertEqual(pi._read_panel_status().event, pi.Command.MENU_SELECT.value)
        self.press("ok")
        self.assertIsNone(pi.active_setting)
        self.press("stop")
        self.idle()

    def test_reject_stale_main_count_and_out_of_range_group_rows(self):
        packet = self.board.read_i2c_block_data(42, pi.Command.PANEL_STATUS.value, pi.protocol.PANEL_STATUS_SIZE)
        with patch.object(self.board, "read_i2c_block_data", return_value=packet):
            for page, count, row in ((pi.Page.MAIN, 11, 0), (pi.Page.CONNECTIONS, 7, 3),
                                     (pi.Page.CALIBRATE, 7, 2), (pi.Page.MAINTENANCE, 7, 3)):
                packet[8], packet[9], packet[11] = page, row, count
                packet[-1] = pi.protocol.crc8(packet[:-1])
                self.assertIsNone(pi._read_panel_status())

    def test_lost_reply_cannot_start_calibration(self):
        self.settings(3, 1)
        self.press("ok")
        self.group(pi.Page.CALIBRATE, 0)
        self.board.key("down")
        pi.ask_arduino()  # Receiver discarded a completed Wire transaction.
        before = self.board.ticks
        self.press("ok")
        self.assertLess(self.board.ticks - before, 100 * 64)
        self.group(pi.Page.CALIBRATE, 1)
        self.assertTrue(pi.display.controls.local_only)

    def test_awb_write_failure(self):
        self.settings(1)
        self.press("ok")
        self.board.fault = "lost"
        self.press("ok")
        self.board.fault = None
        pi.loop()
        self.main(1)
        self.press("down")
        self.main(2)

    def test_reset_drops_menu_and_restores_controls(self):
        self.settings()
        self.boot()
        self.idle()
        self.assertIsNotNone(pi.shutter_speed)
        self.assertTrue(pi.display.controls.ready)

    def test_notice_follows_idle_screen_without_covering_winding_or_preview(self):
        self.patch(pi, _translations={}, current_locale="en")
        pi._load_locale("en")
        pi.show_screen("ready-to-scan-net")
        before = pi.display.overlay.copy()
        since = pi.idle_since
        notices = pi.state.notices
        notices.installed = (1, 3, 0)
        notices.next_check = pi.time.time() + 600
        notices.current = pi.update_notice.Notice("v1.4.0", "a" * 40, "Short notes")
        self.press("release")
        self.assertEqual(pi.state.notice_text, "Firmware v1.4.0 available")
        self.assertEqual(pi.idle_since, since)
        self.assertEqual(pi.display.overlay.shape, (480, 800, 4))
        self.assertEqual(pi.camera.set_overlay.call_args.args[0].shape, (480, 640, 4))
        self.assertFalse(np.array_equal(before[286:330], pi.display.overlay[286:330]))
        np.testing.assert_array_equal(before[:286], pi.display.overlay[:286])
        np.testing.assert_array_equal(before[330:], pi.display.overlay[330:])
        self.press("back")  # Rewind with the lamp off.
        self.press("release")
        self.assertNotEqual(self.board.motor, 0)
        self.assertFalse(pi.state.notice_text)
        self.assertEqual(pi.preview_zoom, 0)
        self.press("stop")
        pi.state.notice_retry = 0
        self.press("release")
        self.assertTrue(pi.state.notice_text)
        self.press("lamp")
        self.assertEqual(pi.display.mode, "Preview")
        self.assertIsNone(pi.current_screen)
        self.assertFalse(pi.threading.Thread.called)

    def test_forward_preview(self):
        self.press("ok")
        self.assertNotEqual(self.board.motor, 0)
        self.assertEqual((pi.preview_zoom, pi.current_screen), (1, None))
        self.press("lamp")
        self.press("release")
        self.assertEqual(pi.preview_zoom, 0)
        self.assertNotEqual(self.board.motor, 0)
        self.press("stop")
        self.assertEqual(self.board.motor, 0)

    def test_forward_threading(self):
        self.board.film(False, 52)  # Let the 500 ms film-end debounce expire.
        pi.loop()
        self.assertTrue(pi.state.gate_empty)
        self.press("ok")
        self.assertEqual(pi.preview_zoom, 0)
        self.board.film(True)
        pi.loop()
        self.assertEqual((pi.preview_zoom, pi.current_screen), (1, None))
        pi.loop()
        self.assertFalse(pi.state.gate_empty)
        self.assertEqual((pi.preview_zoom, pi.current_screen), (1, None))
        self.press("lamp")
        self.assertEqual((pi.preview_zoom, pi.current_screen), (0, "ready-to-scan-net"))

    def test_menu_stop_brakes_wind(self):
        self.press("ok")
        self.assertNotEqual(self.board.motor, 0)
        self.board.write_i2c_block_data(42, 140, [69, 186])
        self.press("release")
        self.assertEqual(self.board.motor, 0)

    def test_remote_stop_retries_a_lost_write_but_a_step_never_repeats(self):
        self.press("back")
        self.assertNotEqual(self.board.motor, 0)
        write = self.board.write_i2c_block_data

        def lose_first(*args):
            if bus.call_count == 1:
                raise OSError(errno.EIO, "lost")
            return write(*args)

        with patch.object(self.board, "write_i2c_block_data", side_effect=lose_first) as bus:
            with self.assertLogs(level="WARNING"):
                self.remote("stop")
            self.assertEqual(bus.call_count, 2)
            self.assertEqual(self.board.motor, 0)
            bus.reset_mock()
            controls, context = pi.display.controls, pi.display.context
            self.assertTrue(controls.press("step", controls.ticket(context), context))
            with self.assertLogs(level="WARNING"):
                self.assertFalse(pi._send_remote_button())
            self.assertEqual(bus.call_count, 1)

    def test_drive_removed_in_settings(self):
        pi.storage_location = 1
        self.patch(pi, _usb_checked=lambda: False, _get_mount_device=lambda _: "/dev/sda",
                   _get_block_device_name=lambda _: "sda", _find_usb_speed=lambda _: 480)
        with patch.object(pi.os.path, "ismount", return_value=True):
            pi._check_usb3_speed_warning()
        self.assertEqual(pi.current_screen, "no-usb3-drive")
        self.settings()
        self.press("back")
        self.idle()
        self.assertEqual(pi.current_screen, "no-drive-connected")

    def test_unsupported_overlay(self):
        pi.camera.set_overlay.side_effect = RuntimeError("Overlays not supported")
        self.remote("settings")
        self.assertEqual(pi.display.mode, "Menu")
        self.assertFalse(pi.display.controls.ready)

    def test_write_applied_before_error_and_late_duplicate(self):
        self.settings(1)
        self.press("ok")
        self.board.fault = "applied"
        self.press("ok")
        self.board.fault = None
        self.main(1)
        previous = self.board.last
        self.remote("step")
        self.board.transfer(*previous)
        self.main(2)
        for _ in range(3):
            self.remote("step")
        self.remote("forward")
        self.group(pi.Page.CONNECTIONS, 0)
        self.remote("step")
        self.press("ok")
        self.assertTrue(pi.wifi_mode)
        self.assertFalse(pi.display.controls.ready)
        self.assertFalse(pi.display.controls.press("stop", None, pi.display.context))
        self.assertNotIn("stopOnly", json.loads(pi.display.snapshot({}, control=True)))
        self.board.write_i2c_block_data(42, 140, [67, 188])  # Remote Back in a private page
        self.press("release")
        self.assertTrue(pi.wifi_mode)
        self.press("back")
        self.group(pi.Page.CONNECTIONS, 1)
        self.remote("reverse")
        self.main(5)
        self.remote("reverse")
        self.idle()

    def test_unconfirmed_row_inhibits_ok_until_next_press(self):
        self.settings(3, 1)
        self.press("ok")
        self.group(pi.Page.CALIBRATE, 0)
        self.board.bad_status = True
        self.press("down")
        self.assertEqual(pi.menu_selected, 0)
        self.assertFalse(pi.display.controls.ready)
        self.board.bad_status = False
        self.board.fault = "lost"
        self.press("release")
        self.assertEqual(pi.menu_selected, 1)
        self.assertFalse(pi.display.controls.ready)
        before = self.board.ticks
        self.press("ok")
        self.assertLess(self.board.ticks - before, 100 * 64)
        self.board.fault = None
        pi.loop()
        self.group(pi.Page.CALIBRATE, 1)
        with patch.object(pi, "_save_motor_calib") as save:
            self.press("ok")
            save.assert_called_once_with(255)
        self.assertGreater(self.board.ticks - before, 3000 * 64)
        self.assertEqual(self.board.motor, 0)

    def test_only_physical_ok_opens_ssh_and_back_dismisses_the_screen(self):
        self.settings(5, 2)
        controls = pi.display.controls
        self.assertFalse(controls.press("forward", controls.ticket(pi.display.context), pi.display.context))
        with patch.object(pi.temporary_ssh, "Access") as access, \
                patch.object(pi.overlays, "ssh", return_value=self.private) as paint:
            pi._dispatch_settings(pi.Command.SSH_ENTER, [])
            self.board.write_i2c_block_data(42, 140, [71, 184])  # Remote OK
            self.press("release")
            access.assert_not_called()
            self.group(pi.Page.CONNECTIONS, 2)
            login = access.return_value
            login.start.return_value = "0123456789"
            login.poll.return_value = None
            self.board.fault = "lost"
            self.press("ok")
            self.board.fault = None
            self.press("release")
            login.start.assert_called_once()
            self.assertEqual(self.board.mode, pi.Page.SSH)
            self.assertEqual(pi.display.mode, pi.monitor.SSH_SCREEN)
            self.assertEqual(pi.state.displayed_panel, (pi.Page.SSH, 2))
            self.assertFalse(controls.ready)
            self.assertIsNone(pi.display.overlay)
            self.assertIsNone(pi.pending_overlay)
            self.assertFalse(pi.pairing_mode)
            self.assertFalse(any("0123456789" in str(key) for key in pi.overlay_cache))
            snapshot = json.loads(pi.display.snapshot({}, control=True))
            self.assertFalse({"ticket", "stopOnly"} & snapshot.keys())
            self.assertNotIn("0123456789", str(snapshot))
            paint.assert_called_once_with(login, "0123456789", pi._, size=pi.preview_size)
            self.board.write_i2c_block_data(42, 140, [67, 188])  # Remote Back
            self.press("release")
            login.close.assert_not_called()
            login.poll.return_value = "redraw"
            pi.loop()
            paint.assert_called_with(login, None, pi._, size=pi.preview_size)
            login.poll.return_value = None
            self.press("back")
            login.close.assert_called_once()
            self.assertIsNone(pi.state.ssh)
            self.group(pi.Page.CONNECTIONS, 2)

    def test_ssh_expiry_stop_and_failed_revocation(self):
        with patch.object(pi.temporary_ssh, "Access") as access, \
                patch.object(pi.overlays, "ssh", return_value=self.private):
            login = access.return_value
            self.settings(5, 2)
            self.press("ok")
            login.poll.return_value = "close"
            pi.loop()
            self.group(pi.Page.CONNECTIONS, 2)
            login.close.assert_called_once()
            login.poll.return_value = None
            self.press("ok")
            login.close.side_effect = [False, True, True]
            with self.assertLogs(level="ERROR"):
                self.press("stop")
            self.assertEqual(self.board.mode, pi.Page.SSH)
            self.assertFalse(pi.display.controls.ready)
            login.poll.return_value = "close"
            pi.loop()
            self.group(pi.Page.CONNECTIONS, 2)
            login.poll.return_value = None
            self.press("ok")
            self.press("stop")
            self.idle()
            self.assertEqual(login.close.call_count, 4)

    def test_wired_pairing_opens_private_page_with_transport_stopped(self):
        requests = MagicMock(waiting=False, deadline=pi.time.monotonic() + 2)
        requests.poll.side_effect = lambda now, idle: bool(idle and not requests.waiting)
        check = MagicMock(deferred_code="001234")
        check.login_requested.is_set.return_value = False
        self.patch(pi, pairing_requests=requests, pairing_automatic=False, pairing_session=None,
                   pairing_display=None, pairing_deadline=None, _enter_pairing_mode=enter_pairing,
                   _can_offer_pairing=lambda: True, _start_pairing_check=MagicMock(return_value=check),
                   _enable_pairing_password=MagicMock(return_value=True), current_screen="no-host-computer-paired-yet")
        self.patch(pi.scanner_identity, scanner_id=lambda: "10000000abcd1234")
        self.patch(pi.manage, display_name=lambda: "Unnamed Scanner", _revoke_otp=MagicMock())
        self.patch(pi.overlays, pairing=MagicMock(return_value=self.private))
        pi.state.startup_confirmed = True
        pi.loop()
        requests.waiting = True
        self.press("release")
        self.assertTrue(pi.pairing_automatic)
        self.assertEqual(self.board.mode, pi.Page.PAIRING)
        self.assertEqual(pi.display.mode, pi.monitor.PAIRING_SCREEN)
        self.assertEqual(self.board.motor, 0)
        requests.shown.assert_called_once()
        pi._enable_pairing_password.assert_not_called()
        check.login_requested.is_set.return_value = True
        pi.loop()
        pi._enable_pairing_password.assert_called_once_with("001234", pi.pairing_session)
        check.login_ready.set.assert_called_once()
        self.press("back")
        self.idle()
        self.assertFalse(pi.pairing_automatic)
        pi.manage._revoke_otp.assert_called_once()

    def test_stop_and_sleep_keep_failed_pairing_revocation_visible(self):
        for action in (lambda: self.press("stop"), pi._enter_sleep_mode):
            self.settings(5, 0)
            self.press("ok")
            with patch.multiple(pi, pairing_session="a"*32, pairing_deadline=pi.time.monotonic() + 120), \
                    patch.object(pi.manage, "_revoke_otp", side_effect=[OSError(), None]) as revoke:
                with self.assertLogs(level="ERROR"):
                    action()
                self.assertTrue(pi.pairing_mode)
                self.assertFalse(pi.sleep_mode)
                self.assertEqual(pi.display.mode, pi.monitor.PAIRING_SCREEN)
                pi._poll_access(pi.pairing_deadline)
                pi.loop()
                self.assertFalse(pi.pairing_mode)
                self.assertEqual(revoke.call_count, 2)
                self.group(pi.Page.CONNECTIONS, 0)
                self.press("stop")
                self.idle()

    def test_deferred_pairing_exit_retries(self):
        self.settings(5, 0)
        self.press("ok")
        self.assertIsNone(pi.display.overlay)
        self.assertFalse(pi.display.controls.ready)
        self.board.fault = "lost"
        pi._cancel_pairing_mode()
        pi.loop()
        self.assertFalse(pi.display.controls.ready)
        self.board.fault = None
        pi.loop()
        self.group(pi.Page.CONNECTIONS, 0)
        self.remote("step")
        self.group(pi.Page.CONNECTIONS, 1)

    def test_lost_confirmation_pixels_cannot_authorize_reset(self):
        self.settings(4, 2)
        self.press("ok")
        with patch.object(pi, "_reset_settings") as reset:
            with patch.object(pi.overlays, "menu", return_value=None):
                self.press("down")
            self.press("ok")
            reset.assert_not_called()
            self.assertFalse(pi.display.controls.ready)
            self.press("stop")
            self.idle()

    def test_busy_notice_cannot_authorize_reset(self):
        self.settings(4, 2)
        self.press("ok")
        self.press("down")
        with patch.object(pi, "_reset_settings") as reset:
            with patch.object(pi.state.transfer, "busy", return_value=True):
                self.press("ok")
            self.assertNotEqual(pi.current_screen, "unpair_confirm")
            self.press("ok")
            self.assertEqual(pi.current_screen, "unpair_confirm")
            self.assertEqual(pi.unpair_confirmation_selected, 0)
            reset.assert_not_called()

    def test_service_waits_for_panel_ack_before_reporting_ready(self):
        pi.state.startup_confirmed = False
        pi.state.needs_setup = True
        pi._reset_panel()
        with patch.object(pi, "_notify_ready") as ready:
            pi.loop()
            ready.assert_not_called()
            pi.loop()
            ready.assert_not_called()
            self.board.fault = "lost"
            pi.loop()
            ready.assert_not_called()
            self.board.fault = None
            pi.loop()
            pi.loop()
            ready.assert_called_once()

    def test_confirmed_reset_restarts_before_any_other_press(self):
        self.settings(4, 2)
        with patch.object(pi, "_reset_settings") as reset, patch.object(pi.state.transfer, "busy", return_value=False), \
                patch.object(pi, "unpair_in_progress", False):
            self.press("ok")
            self.press("down")
            with self.assertRaises(SystemExit) as restart:
                self.press("ok")
            self.assertEqual(restart.exception.code, 75)
            reset.assert_called_once()

    def test_reset_and_wake_from_settings_pages(self):
        for sleep in (False, True):
            for path in ((), (0,), (1,), (2,), (3,), (3, 0), (3, 1), (4,), (4, 0), (4, 2),
                         (5,), (5, 0), (5, 1), (6,)):
                with self.subTest(sleep=sleep, path=path):
                    self.settings(*path)
                    if path:
                        self.press("ok")
                        self.assertGreater(self.board.mode, 1)
                    if sleep:
                        pi._enter_sleep_mode()
                        self.assertEqual(pi.display.mode, "Asleep")
                        pi._exit_sleep_mode()
                        self.assertFalse(pi.sleep_mode)
                        self.assertFalse(pi.display.controls.ready)
                    self.boot()
                    self.idle()
                    self.assertTrue(pi.display.controls.ready)
                    self.assertIsNotNone(pi.shutter_speed)
                    self.assertEqual(self.board.motor, 0)

    def test_init_and_board_requests_retry_after_dropped_replies(self):
        self.settings(1)
        self.press("ok")
        pi.state.needs_setup = True
        pi._reset_panel()
        pi.loop()
        for cmd in (pi.Command.SET_INITVALUES, pi.Command.BOARD_REV):
            self.assertEqual(pi.ask_arduino()[0], cmd.value)
            self.press("ok")
            self.assertEqual(self.board.motor, 0)
            self.assertFalse(pi.display.controls.ready)
            pi.loop()
        self.idle()
        self.assertTrue(pi.display.controls.ready)

    def test_firmware_mismatch_never_arms(self):
        pi.state.needs_setup = True
        self.board.bad_status = True
        pi.loop()
        self.assertTrue(pi.state.needs_setup)
        self.assertFalse(pi._read_transport_status().armed)
        self.assertFalse(pi.display.controls.ready)
        self.board.bad_status = False
        for _ in range(3):
            pi.loop()
        self.assertTrue(pi.display.controls.ready)

    def test_every_panel_key_only_wakes_until_released(self):
        pi.GPIO.input.return_value = 1
        for key in ("up", "back", "zoom", "lamp", "scan", "ok", "down", "stop"):
            with self.subTest(key=key):
                pi.GPIO.output.reset_mock()
                pi._enter_sleep_mode()
                self.assertEqual(pi.GPIO.output.call_args_list, [
                    call(pi.UC_POWER_GPIO, pi.GPIO.LOW), call(pi.UC_POWER_GPIO, pi.GPIO.HIGH)])
                self.reset_board()
                self.assertFalse(pi._poll_sleep_button(10))
                self.board.key(key, hold=True)
                self.assertTrue(pi._poll_sleep_button(10.1))
                self.assertFalse(pi.sleep_mode)
                self.assertFalse(pi._read_transport_status().armed)
                self.assertFalse(pi.display.controls.ready)
                for _ in range(5):
                    self.board.key(key, hold=True)
                    pi.loop()
                self.assertTrue(pi.display.controls.ready)
                for _ in range(210 if key in ("lamp", "stop") else 2):
                    self.board.key(key, hold=True)
                # Ignore a remote step received before the wake key comes up.
                self.board.write_i2c_block_data(42, pi.Command.REMOTE_BUTTON.value, [6, 249])
                self.press("release")
                self.idle()
                status = pi._read_transport_status()
                self.assertTrue(status.armed)
                self.assertFalse(status.scanning or status.lit or self.board.steps)
                self.press("lamp")
                self.assertTrue(pi._read_transport_status().lit)

    def test_power_shares_clock_and_short_panel_tap_survives_bad_read(self):
        pi.GPIO.input.return_value = 0
        with patch.object(pi, "_read_panel_status") as read:
            for now in (10, 10.1, 11.5):
                self.assertTrue(pi._poll_sleep_button(now))
            self.assertTrue(pi.sleep_mode)
            read.assert_not_called()
        self.reset_board()
        pi.GPIO.input.return_value = 1
        self.board.key("scan")
        self.board.bad_status = True
        self.assertFalse(pi._poll_sleep_button(11.6))
        self.board.bad_status = False
        self.assertTrue(pi._poll_sleep_button(11.7))
        self.assertFalse(pi.sleep_mode)
        for _ in range(5):
            self.press("release")
        self.idle()
        self.assertFalse(pi.state.scanning or self.board.steps)

    def preview_cycle(self):
        self.patch(pi, _check_roll_conflict=MagicMock(), _poll_transfer=MagicMock(),
                   _poll_target=MagicMock(), _is_paired=lambda: True, sync_usb_resources=MagicMock(),
                   _check_usb_power_warning=MagicMock(), _select_resolution=MagicMock())
        pi.GPIO.input.return_value = 1
        service = pi.ServiceCycle()

        def step(now, key="release"):
            self.board.key(key)
            with patch.object(pi.time, "monotonic", return_value=now):
                self.assertTrue(service.step(now))

        return step

    def test_lamp_preview_gets_a_full_idle_timeout_and_powers_down(self):
        step = self.preview_cycle()
        pi.idle_since = 1
        step(900, "lamp")
        self.assertTrue(pi._read_transport_status().lit)
        self.assertIsNone(pi.current_screen)
        step(1799.9)
        self.assertFalse(pi.sleep_mode)
        step(1800)
        self.assertTrue(pi.sleep_mode)
        self.assertEqual(pi.preview_zoom, 0)
        self.assertEqual(pi.GPIO.output.call_args_list, [
            call(pi.UC_POWER_GPIO, pi.GPIO.LOW), call(pi.UC_POWER_GPIO, pi.GPIO.HIGH)])
        self.reset_board()
        self.assertFalse(pi._read_transport_status().lit)
        self.assertEqual(pi._read_panel_status().event, pi.Command.STANDBY.value)

    def test_single_steps_between_polls_restart_the_preview_timeout(self):
        step = self.preview_cycle()
        step(10, "lamp")
        for now, key in ((909, "down"), (1808, "up")):
            self.board.key(key)
            self.board.finish_step()
            step(now)
            step(now + 1)
            self.assertFalse(pi.sleep_mode)
            self.assertTrue(pi._read_transport_status().lit)
        step(2707.9)
        self.assertFalse(pi.sleep_mode)
        step(2708)
        self.assertTrue(pi.sleep_mode)

    def test_preview_sleep_waits_for_the_last_transfer(self):
        step = self.preview_cycle()
        step(10, "lamp")
        pi.state.transfer.draining = True
        pi.show_screen("waiting-for-files-to-sync")
        step(910)
        self.assertFalse(pi.sleep_mode)
        pi.state.transfer.draining = False
        step(911)
        self.assertTrue(pi.sleep_mode)

    def test_preview_retries_a_missing_stop_confirmation_without_restarting_timeout(self):
        step = self.preview_cycle()
        step(10, "lamp")
        read = self.board.read_i2c_block_data

        def missed_status(address, register, size):
            if register == pi.Command.STEP_TIMING.value:
                raise OSError()
            return read(address, register, size)

        with patch.object(self.board, "read_i2c_block_data", missed_status):
            step(910)
            self.assertFalse(pi.sleep_mode)
        step(910.1)
        self.assertTrue(pi.sleep_mode)

    def test_zoom_preview_waits_a_full_timeout_after_winding_stops(self):
        step = self.preview_cycle()
        step(10, "zoom")
        self.assertEqual(pi.preview_zoom, 3)
        step(910, "back")  # Start rewinding on the poll that would put the scanner to sleep.
        step(1811)
        self.assertNotEqual(self.board.motor, 0)
        self.assertFalse(pi.sleep_mode)
        step(1820, "stop")
        self.assertEqual(self.board.motor, 0)
        step(2719.9)
        self.assertFalse(pi.sleep_mode)
        step(2720)
        self.assertTrue(pi.sleep_mode)

    def test_idle_timeout_and_missing_standby_keep_power_wake(self):
        step = self.preview_cycle()
        pi.idle_since = 1
        step(901)
        self.assertTrue(pi.sleep_mode)
        self.reset_board()
        with patch.object(self.board, "read_i2c_block_data", side_effect=OSError()):
            self.assertFalse(pi._poll_sleep_button(901.5))
            self.assertIsNotNone(pi.state.standby_deadline)
            self.assertFalse(pi._poll_sleep_button(903.1))
        self.assertIsNone(pi.state.standby_deadline)
        pi.GPIO.output.assert_called_with(pi.UC_POWER_GPIO, pi.GPIO.LOW)
        pi.GPIO.input.return_value = 0
        self.assertTrue(pi._poll_sleep_button(904))
        self.assertTrue(pi._poll_sleep_button(904.1))
        self.assertFalse(pi.sleep_mode)
        pi.GPIO.output.assert_called_with(pi.UC_POWER_GPIO, pi.GPIO.HIGH)

    def test_rewind_without_preview_restarts_timeout_after_stop(self):
        step = self.preview_cycle()
        pi.idle_since = 1
        step(901, "back")
        step(1802)
        self.assertFalse(pi.sleep_mode)
        self.assertNotEqual(self.board.motor, 0)
        self.assertEqual(pi.preview_zoom, 0)
        step(1803, "stop")
        step(2702.9)
        self.assertFalse(pi.sleep_mode)
        step(2703)
        self.assertTrue(pi.sleep_mode)

    def test_status_sleep_checks_motor_even_if_movement_report_was_lost(self):
        step = self.preview_cycle()
        self.board.film(False, 70)
        step(10)
        self.assertEqual(pi.current_screen, "insert-film")
        self.board.key("ok")
        self.board.key("release")
        self.assertEqual(pi.ask_arduino()[3], 2)
        step(910)
        self.assertFalse(pi.sleep_mode)
        self.assertNotEqual(self.board.motor, 0)
        self.assertEqual(pi.preview_zoom, 0)

    def test_still_configured_controller_is_powered_off(self):
        pi.GPIO.input.return_value = 1
        pi._enter_sleep_mode()
        # Simulate a controller that did not actually reset.
        self.assertFalse(pi._poll_sleep_button(10))
        pi.GPIO.output.assert_called_with(pi.UC_POWER_GPIO, pi.GPIO.LOW)
        self.assertIsNone(pi.state.standby_deadline)
        self.assertTrue(pi.sleep_mode)

    def test_sleep_requires_controller_reset_and_remote_can_wake_if_restart_fails(self):
        pi.GPIO.input.return_value = 1
        pi.GPIO.output.side_effect = [OSError(), None, OSError(), None]
        with self.assertLogs(level="ERROR"):
            pi._enter_sleep_mode()
        self.assertFalse(pi.sleep_mode)
        pi.camera.stop.assert_not_called()
        with self.assertLogs(level="ERROR"):
            pi._enter_sleep_mode()
        self.assertTrue(pi.sleep_mode)
        self.assertIsNone(pi.state.standby_deadline)
        controls = pi.display.controls
        self.assertTrue(controls.press("wake", controls.ticket(pi.display.context), pi.display.context))
        with patch.object(pi, "_read_panel_status") as read:
            self.assertTrue(pi._poll_sleep_button(10))
            read.assert_not_called()
        self.assertFalse(pi.sleep_mode)

    def test_wake_waits_for_controller_without_showing_an_error(self):
        pi._enter_sleep_mode()
        with patch.object(pi.time, "monotonic", return_value=10) as clock:
            pi._exit_sleep_mode()
            with patch.object(self.board, "read_i2c_block_data", side_effect=OSError()) as read, \
                    self.assertNoLogs(level="ERROR"):
                for t in (10.1, 10.5, 11.5):
                    clock.return_value = t
                    pi.loop()
                    self.assertTrue(pi.state.needs_setup)
                    self.assertIsNone(pi.state.panel)
                    self.assertFalse(pi.display.controls.ready)
                    self.assertNotEqual(pi.current_screen, "controller-error")
                self.assertEqual(read.call_count, 3)
            for _ in range(3):
                pi.loop()
            self.idle()
            self.assertTrue(pi.display.controls.ready)

    def test_wake_reports_missing_controller_and_bad_panel(self):
        with patch.object(pi.time, "monotonic", return_value=10) as clock:
            pi._enter_sleep_mode()
            pi._exit_sleep_mode()
            clock.return_value = 13
            with patch.object(self.board, "read_i2c_block_data", side_effect=OSError()), \
                    self.assertLogs(level="ERROR"):
                pi.loop()
            self.assertEqual(pi.current_screen, "controller-error")
            self.assertFalse(pi.display.controls.ready)
            self.assertTrue(pi.state.needs_setup)
            for _ in range(3):
                pi.loop()
            self.assertTrue(pi.display.controls.ready)
            pi._enter_sleep_mode()
            pi._exit_sleep_mode()
            self.board.bad_status = True
            with self.assertLogs(level="ERROR"):
                pi.loop()
            self.assertEqual(pi.current_screen, "controller-error")
            self.assertFalse(pi.display.controls.ready)
            self.assertTrue(pi.state.needs_setup)

    def test_wake_orders_service_controller_camera(self):
        for failure in (None, 1, FileNotFoundError()):
            with self.subTest(failure=failure):
                pi._enter_sleep_mode()
                order = []
                def wake(args, **kwargs):
                    self.assertEqual(args[-1], "filmkorn-wake.service")
                    order.append("service")
                    if isinstance(failure, FileNotFoundError):
                        raise failure
                    return MagicMock(returncode=failure)

                pi.subprocess.run.side_effect = wake
                pi.GPIO.output.side_effect = lambda pin, value: order.append("controller")
                pi.camera.start.side_effect = lambda: order.append("camera")
                pi._exit_sleep_mode()
                self.assertEqual(order, ["service", "controller", "camera"])
                pi.subprocess.run.side_effect = None
                self.assertFalse(pi.display.controls.ready)
                self.boot()
                self.idle()

    def test_controller_power_failure_keeps_wake_available(self):
        pi._enter_sleep_mode()
        pi.GPIO.output.side_effect = OSError("no power")
        with self.assertLogs(level="ERROR"):
            pi._exit_sleep_mode()
        self.assertTrue(pi.sleep_mode)
        self.assertEqual(pi.display.mode, "Asleep")
        self.assertFalse(pi.display.controls.ready)
        pi.camera.start.assert_not_called()

    def test_target_error_survives_reboot(self):
        self.settings(0)
        self.press("ok")
        pi.target_validation_error = "ethernet-down"
        self.boot()
        self.assertTrue(pi.target_mode)
        self.assertEqual(self.board.mode, pi.Page.TARGET)
        self.assertTrue(pi.display.controls.ready)
        self.press("back")
        self.assertFalse(pi.target_validation_error)
        self.assertEqual(self.board.mode, pi.Page.TARGET)
        self.press("back")
        self.main(0)

    def test_overlay_retries_without_another_redraw(self):
        self.settings(3, 0)
        pi.camera.set_overlay.side_effect = RuntimeError("Overlays not supported")
        self.press("down")
        self.assertTrue(pi.display.controls.local_only)
        self.assertFalse(pi.display.controls.ready)
        view = json.loads(pi.display.snapshot({}, control=True))
        self.assertNotIn("ticket", view)
        self.assertTrue(view["stopOnly"])
        self.assertNotIn("stopOnly", json.loads(pi.display.snapshot({})))
        before = self.board.ticks
        self.press("ok")
        self.assertLess(self.board.ticks - before, 100 * 64)
        for _ in range(3):
            with patch.object(pi.time, "monotonic", return_value=pi.state.overlay_retry[0]):
                pi.loop()
        self.assertEqual(pi.overlay_retry_count, 4)
        pi.camera.set_overlay.side_effect = None
        with patch.object(pi.time, "monotonic", return_value=pi.state.overlay_retry[0]):
            pi.loop()
        self.group(pi.Page.TRANSPORT, 1)
        self.assertIsNone(pi.state.overlay_retry)
        self.assertTrue(pi.display.controls.ready)
        self.assertTrue(pi.display.controls.local_only)

    def test_private_overlay_retry_never_publishes_secrets(self):
        self.settings(6)
        pi.camera.set_overlay.side_effect = RuntimeError("Overlays not supported")
        self.press("ok")
        for _ in range(9):
            self.assertEqual(pi.display.mode, pi.monitor.PRIVATE_SCREEN)
            self.assertIsNone(pi.display.overlay)
            self.assertNotIn("ticket", json.loads(pi.display.snapshot({}, control=True)))
            self.assertFalse(any(value[0] is self.private for value in pi.display._cached.values()))
            with patch.object(pi.time, "monotonic", return_value=pi.state.overlay_retry[0]):
                pi.loop()
        self.assertFalse(pi.overlay_supported)
        self.assertIsNone(pi.state.overlay_retry)
        self.assertFalse(pi.display.controls.ready)
        self.press("ok")
        pi.RemotePanel.return_value.confirm.assert_not_called()
        pi.camera.set_overlay.side_effect = None
        pi._enter_sleep_mode()
        pi._exit_sleep_mode()
        self.boot()
        self.idle()
        self.assertIsNone(pi.remote_panel)

    def test_usb_limit_notice_follows_destination_and_preview_dismisses_it(self):
        self.patch(pi, _usb_checked=lambda: True, _is_paired=lambda: True)
        pi.state.usb_power_limited = True
        pi.show_screen("insert-film")
        self.assertIsNone(pi._usb_power_notice())
        pi._await_target(1)
        self.assertEqual(pi.current_screen, "no-drive-connected")
        deadline = pi.state.usb_notice_until
        self.assertTrue(deadline)
        pi.storage_location = 1
        pi.state.target_failed = False
        pi.show_ready_to_scan()
        self.assertEqual(pi.state.usb_notice_until, deadline)
        self.assertTrue(pi.ready_to_scan)
        self.assertTrue(pi.display.overlay[75:145, :, :3].any())
        self.assertTrue(pi.camera.set_overlay.call_args.args[0][75:145, :, :3].any())
        self.press("lamp")
        self.assertEqual(pi.display.mode, "Preview")
        self.press("lamp")
        self.assertEqual(pi.current_screen, "ready-to-scan-local")
        self.assertFalse(pi.display.overlay[75:145, :, :3].any())
        pi._await_target(0)
        self.assertIsNone(pi._usb_power_notice())
        pi._await_target(1)
        self.assertTrue(pi._usb_power_notice())

    def test_usb_limit_timeout_keeps_the_ready_screen_and_other_notices(self):
        self.patch(pi, storage_location=1, _usb_checked=lambda: True,
                   _poll_sleep_button=lambda now: False, _check_usb_power_warning=MagicMock(),
                   _check_usb3_speed_warning=MagicMock(), _poll_idle_sleep=MagicMock())
        pi.state.usb_power_limited = True
        pi.show_ready_to_scan()
        pi.state.notice_text = "Firmware v1.4 available"
        pi._render_scan_overlay()
        deadline, since = pi.state.usb_notice_until, pi.idle_since
        before = pi.display.overlay.copy()
        cycle = pi.ServiceCycle()
        cycle.last_usb_check = cycle.last_conflict_check = cycle.last_resolution_check = deadline
        cycle.step(deadline)
        self.assertEqual(pi.idle_since, since)
        self.assertTrue(pi.ready_to_scan)
        self.assertFalse(pi.display.overlay[75:145, :, :3].any())
        np.testing.assert_array_equal(before[145:], pi.display.overlay[145:])
        pi.show_screen("insert-film")
        self.assertIsNone(pi._usb_power_notice())

    def test_usb_limit_does_not_consume_scan_or_mask_a_real_fault(self):
        self.patch(pi, storage_location=1, _usb_checked=lambda: True,
                   _selected_route=lambda: 1, _roll_conflict=lambda: False, say_ready=MagicMock())
        self.patch(pi.state, _prepare_roll_camera=lambda: True, set_raws_path=MagicMock())
        self.patch(pi.state.transfer, begin_scan=lambda: True, check_after_stop=MagicMock())
        pi.state.usb_power_limited = True
        pi.show_ready_to_scan()
        self.assertTrue(pi._usb_power_notice())
        self.press("scan")
        self.assertTrue(pi.state.scanning)
        pi.say_ready.assert_called_once()
        self.assertFalse(pi.state.usb_notice_until)
        with patch.object(pi, "_dmesg_power_warning", return_value="over-current"):
            pi._check_usb_power_warning(after_wake=True)
        self.assertFalse(pi.state.scanning)
        self.assertEqual(pi.current_screen, "too-much-power")
        self.assertIsNone(pi._usb_power_notice())

    def test_unmount_and_target_switch_clear_speed_advisory(self):
        pi.storage_location = 1
        pi.usb3_warning_active = True
        with patch.object(pi.os.path, "ismount", return_value=False):
            pi._check_usb3_speed_warning()
        self.assertFalse(pi.usb3_warning_active)
        pi.usb3_warning_active = True
        pi.storage_location = 0
        pi.show_screen("transport-error")
        self.assertEqual(pi.current_screen, "transport-error")
        self.assertFalse(pi.usb3_warning_active)

    def test_power_fault_requires_explicit_recovery(self):
        for log, blocked in (("Under-voltage detected", True), ("", True),
                             ("Under-voltage detected\nVoltage normalised", False),
                             ("Under-voltage detected\nVoltage normalised\nUnder-voltage detected", True),
                             ("over-current\nVoltage normalised", True)):
            with self.subTest(log=log):
                pi.power_warning_active = True
                pi.subprocess.run.return_value = MagicMock(returncode=0, stdout=log)
                pi._check_usb_power_warning(after_wake=True)
                self.assertEqual(pi.power_warning_active, blocked)

    def test_missing_menu_pixels_do_not_acknowledge_calibration(self):
        self.settings(3, 1)
        self.press("ok")
        self.group(pi.Page.CALIBRATE, 0)
        with patch.object(pi.overlays, "menu", return_value=None):
            self.press("down")
        self.assertFalse(pi.display.controls.ready)
        before = self.board.ticks
        self.press("ok")
        self.assertLess(self.board.ticks - before, 100 * 64)
        self.press("down")
        self.group(pi.Page.CALIBRATE, 0)

    def test_wrong_ack_and_stale_direction_are_harmless(self):
        self.settings()
        self.board.key("down")
        status = pi._read_panel_status()
        pi._transport_write(pi.Command.PANEL_ACK, status.session,
                            bytes([status.revision, 0, pi.Page.MAIN, 0]))
        self.assertEqual(pi._read_panel_status(), status)
        self.press("release")
        self.main(1)
        self.press("back")
        self.idle()
        self.board.write_i2c_block_data(42, 140, [71, 184])
        self.press("release")
        self.assertEqual(self.board.motor, 0)

    def test_no_controller_and_no_camera_hold_controls(self):
        pi.state.needs_setup = True
        with patch.object(pi, "arduino", None):
            pi.loop()
            self.assertTrue(pi.state.needs_setup)
            self.assertFalse(pi.display.controls.ready)
        pi.no_camera = True
        self.boot()
        self.assertFalse(pi.display.controls.ready)
        self.press("ok")
        self.assertEqual(self.board.motor, 0)
