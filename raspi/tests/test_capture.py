"""Run without a camera using python3 -m unittest discover -s raspi/tests."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import fcntl
import json
import struct
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "raspi"))
sys.path.insert(0, str(ROOT / "host-computer/dng-tool/tests"))
from check_dng_normalize import fixture
import raw_histogram
import scanner
import transfer_queue


def mapped_arrays(raw, main):
    buffers = {("raw", False): raw.view("u1"), ("main", True): main}

    def mapped(request, name, *, write=True):
        return nullcontext(SimpleNamespace(array=buffers[name, write]))

    return mapped


read_status = scanner._read_transport_status
end_transport = scanner._end_transport
capture_before = scanner._capture_before
disk_space = scanner.check_available_disk_space
real_screen = scanner.show_screen


class DngWriter(unittest.TestCase):
    def test_packs_raw_with_model_and_distinct_binary_ids(self):
        request = MagicMock()
        request.config = Capture.config()
        request.picam2.camera_properties = {"Model": "imx477"}
        request.get_metadata.return_value = {"SensorTimestamp": 12345678901}
        pixels = object()
        mapped = MagicMock(side_effect=lambda *a, **kw: nullcontext(SimpleNamespace(array=pixels)))
        ids = set()

        def pack(raw):
            self.assertIs(raw, pixels)
            self.assertEqual(tags[50708], "RaspberryPi imx477")
            self.assertIsInstance(tags[50781], bytes)
            self.assertEqual(len(tags[50781]), 16)
            ids.add(tags[50781])
            return bytearray(fixture(model=tags[50708], uid=tags[50781])[0])

        tags = {}
        camera = MagicMock()
        camera.return_value.tags.set.side_effect = tags.__setitem__
        writer = MagicMock()
        writer.return_value.convert.side_effect = pack
        modules = {
            "picamera2": SimpleNamespace(MappedArray=mapped),
            "pidng.camdefs": SimpleNamespace(Picamera2Camera=camera),
            "pidng.core": SimpleNamespace(PICAM2DNG=writer),
            "pidng.dng": SimpleNamespace(Tag=SimpleNamespace(UniqueCameraModel=50708, RawDataUniqueID=50781)),
        }
        with patch.dict(sys.modules, modules):
            for _ in range(2):
                tags.clear()
                scanner.scan_dng.encode(request, scanner.HALF_RESOLUTION)
                camera.assert_called_with(request.config["raw"], request.get_metadata.return_value, "imx477")
                self.assertIsNot(camera.call_args.args[0], request.config["raw"])
                mapped.assert_called_with(request, "raw", write=False)
                writer.return_value.options.assert_called_with(compress=False)
        self.assertEqual(len(ids), 2)

    def test_bad_capture_tags_never_reach_the_queue(self):
        request = MagicMock(config=Capture.config())
        for frame in (fixture(), fixture(model="RaspberryPi imx478"),
                      fixture(model="RaspberryPi imx477", uid=b"12345678901")):
            with patch.object(scanner.scan_dng, "_pack", return_value=(bytearray(frame[0]), None)), \
                    self.assertRaises(ValueError):
                scanner.scan_dng.encode(request, scanner.HALF_RESOLUTION)


class Capture(unittest.TestCase):
    @staticmethod
    def config(size=scanner.HALF_RESOLUTION):
        return {"sensor": {"output_size": size, "bit_depth": 12},
                "raw": {"size": size, "format": "SGRBG12", "stride": 2 * size[0]},
                "main": {"size": (640, 480)}}

    def controller_status(self, *, attempts=3):
        state = scanner.state
        pot = state.manual_pot if state.manual_pot is not None else 500
        flags = 133 if attempts == 1 else self.flags
        return scanner.TransportStatus(flags, 100, 0, self.token, self.sequence, pot)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "00000000.dng"

        def pack_dng(request, measure):
            reading = measure(request.raw, request.config["raw"]) if measure else None
            return bytearray(request.pack_dng()), reading

        pack = patch.object(scanner.scan_dng, "_pack", pack_dng)
        pack.start()
        self.addCleanup(pack.stop)
        self.camera = MagicMock()
        self.camera.camera_properties = {"ScalerCropMaximum": (0, 0, 4056, 3040)}
        self.camera.sensor_modes = [{"size": size, "bit_depth": 12, "unpacked": "SBGGR12"}
                                    for size in (scanner.HALF_RESOLUTION, scanner.FULL_RESOLUTION)]
        self.camera.camera_configuration.return_value = self.config()
        self.camera.create_preview_configuration.side_effect = lambda **kwargs: kwargs
        self.camera.configure.side_effect = lambda config: setattr(
            self.camera.camera_configuration, "return_value", self.config(config["raw"]["size"]))
        self.now = 2_000_000_000
        clock = patch.object(scanner.time, "monotonic_ns", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.gpio = MagicMock()
        self.gpio.input.side_effect = lambda pin: scanner.current_resolution_switch
        self.controls = {}
        self.camera.set_controls.side_effect = self.controls.update
        state = scanner.State()
        self.token = state.roll.token = 0x12345678
        self.sequence = 1
        self.flags = 39
        self.addCleanup(state.transfer.release_scan_lock)
        lock_dir = tempfile.TemporaryDirectory()
        self.addCleanup(lock_dir.cleanup)
        lock = patch.object(scanner.manage, "LOCK", Path(lock_dir.name) / "scan.lock")
        lock.start()
        self.addCleanup(lock.stop)
        counter = patch.object(scanner.scan_transfer, "LAST_ROLL", Path(lock_dir.name) / "last-roll")
        counter.start()
        self.addCleanup(counter.stop)
        state.roll.path_pattern = str(self.path)
        queue = Path(lock_dir.name) / "ramdisk"
        queue.mkdir()
        mocks = patch.multiple(
            scanner, create=True, camera=self.camera, state=state,
            controls=MagicMock(), Transform=MagicMock(), PanelPreview=lambda: MagicMock(wide=False),
            arduino=MagicMock(), arduino_i2c_address=42,
            current_resolution_switch=1, GPIO=self.gpio, last_resolution_label="2K Raw",
            camera_running=True, shutter_speed=None, display=scanner.monitor.Monitor(),
            last_status_screen=None, ready_to_scan=False,
            RAW_DIRS_PATH=str(queue) + "/", _selected_route=lambda: scanner.storage_location,
            last_shutter_value=None, last_fps_label=None,
            preview_zoom=0, raw_preview=None, current_screen=None,
            awb_stored_idx=scanner.AWB_ON, active_setting=None,
            AWB_FILE=str(self.path.parent / ".awb_mode"),
            EXPOSURE_LOCK_FILE=str(self.path.parent / ".exposure_lock"),
            preview_started=True, overlay_ready=True, default_scaler_crop=None,
            pending_overlay=None, preview_size=(640, 480),
            _check_pairing_file_mtimes=MagicMock(), tell_arduino=MagicMock(),
            _read_transport_status=self.controller_status, _end_transport=MagicMock(return_value=True),
            _capture_before=lambda deadline, download=None: self.camera.capture_request(),
            show_screen=MagicMock(), sleep=MagicMock(), check_available_disk_space=MagicMock(),
        )
        mocks.start()
        self.addCleanup(mocks.stop)

    def send(self, command, pot=0, flags=0):
        if command in (scanner.Command.START_SCAN, scanner.Command.SHOOT_RAW, scanner.Command.STOP_SCAN):
            self.sequence = pot
            self.flags = {8: 39, 5: 71, 9: 9}[command.value]
        with patch.object(scanner, "ask_arduino", return_value=[command.value, pot & 255, pot >> 8, flags]):
            scanner.loop()

    def gate_frame(self, *, level=3865, sample=None, gain=1, exposure=None, edge=None, data=None):
        request = MagicMock()
        request.config = self.config()
        self.now += 100_000_000
        request.get_metadata.return_value = {
            "SensorTimestamp": self.now,
            "ExposureTime": exposure or self.controls["ExposureTime"], "AnalogueGain": gain}
        request.pack_dng.side_effect = lambda: data if data is not None else fixture(model="RaspberryPi imx477")[0]
        raw = np.full((1520, 2028), level, dtype="<u2")
        if sample is not None:
            raw[759, 1015] = sample
        if edge is not None:
            raw[0, 366] = edge
        main = np.zeros((480, 640, 4), dtype="u1")
        self.gate_display = main

        scanner.raw_preview.refresh_at = 0
        with patch.object(scanner, "MappedArray", mapped_arrays(raw, main), create=True):
            scanner._preview_frame(request)
        return request

    def arm_gate(self):
        self.send(scanner.Command.IDLE)
        self.assertIsNotNone(scanner.state.flat_capture)
        self.now += 1_000_000_000

    def confirm_gate(self, **kwargs):
        self.gate_frame().pack_dng.assert_not_called()
        self.send(scanner.Command.IDLE)
        return self.gate_frame(**kwargs)

    def test_scan_and_pairing_exclude_each_other(self):
        state = scanner.state
        with patch.multiple(scanner, storage_location=0, shutter_speed=10000,
                            _is_paired=lambda: True, ethernet_sync_ready=True,
                            _is_ethernet_up=lambda: True, say_ready=MagicMock(),
                            RAW_DIRS_PATH=str(self.path.parent) + "/"), \
                patch.object(state, "set_raws_path"), scanner.manage.LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertLogs(level="WARNING"):
                state.start_scan([1, 0, 0])
            self.assertFalse(state.scanning)
            fcntl.flock(lock, fcntl.LOCK_UN)
            state.start_scan([1, 0, 0])
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state.stop_scan()
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_pairing_screen_identifies_the_selected_scanner(self):
        with patch.object(scanner.scanner_identity, "scanner_id", return_value="1000000000abcdef"), \
                patch.object(scanner.manage, "display_name", return_value="Super 8"), \
                patch.object(scanner, "_start_pairing_check"), \
                patch.object(scanner, "_set_private_overlay") as private, \
                patch.object(scanner, "_enable_pairing_password", return_value=True), \
                patch.multiple(scanner, pairing_mode=False, pairing_session=None, pairing_deadline=None,
                               pairing_display=None, current_screen=None), \
                patch.object(scanner.overlays, "pairing") as screen:
            scanner._enter_pairing_mode()
            self.assertEqual(screen.call_args.args[:2], ("Super 8", "ABCDEF"))
            self.assertRegex(screen.call_args.args[2], "^[0-9]{6}$")
            private.assert_called_once_with(screen.return_value, None)

    def test_pairing_restart_draws_only_for_active_mac_setup(self):
        layout = struct.pack("=21I", 800, 480, 800, 480, 0, 0, 16, 0,
                             11, 5, 0, 5, 6, 0, 0, 5, 0, 0, 0, 0, 0)
        with tempfile.TemporaryDirectory() as temp, patch.object(scanner.manage, "SSH", Path(temp)), \
                patch.object(scanner, "_load_locale_setting", return_value="de"), \
                patch.object(scanner, "_load_locale") as load, \
                patch.object(scanner.console_display, "open", create=True) as opened, \
                patch.object(fcntl, "ioctl", return_value=layout), patch.object(Path, "read_text", return_value="1600"), \
                patch.object(scanner.overlays, "status", return_value=np.zeros((480, 800, 4), dtype=np.uint8)) as status:
            self.assertFalse(scanner._show_pairing_restart())
            (Path(temp) / scanner.manage.JOURNAL).touch()
            self.assertFalse(scanner._show_pairing_restart())
            opened.assert_not_called()
            (Path(temp) / scanner.manage.OWNER).touch()
            fb = opened.return_value.__enter__.return_value
            fb.write.return_value = 800 * 480 * 2
            self.assertTrue(scanner._show_pairing_restart())
            load.assert_called_once_with("de")
            status.assert_called_once_with("connecting-mac", scanner._, size=(800, 480))
            opened.assert_called_once_with("/dev/fb0", "r+b", buffering=0)
            self.assertEqual(len(fb.write.call_args.args[0]), 800 * 480 * 2)

    def test_pairing_restart_handles_other_displays_and_missing_console(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(scanner.manage, "SSH", Path(temp)), \
                patch.object(scanner, "_load_locale"), patch.object(scanner.console_display, "text") as text, \
                patch.object(scanner.console_display, "framebuffer", side_effect=ValueError):
            for name in (scanner.manage.JOURNAL, scanner.manage.OWNER):
                (Path(temp) / name).touch()
            self.assertTrue(scanner._show_pairing_restart())
            text.assert_called_once_with(scanner._("pairing.connecting"), scanner._("pairing.restarting"))
            text.side_effect = OSError
            self.assertFalse(scanner._show_pairing_restart())
        colors = np.array([[[255, 0, 0, 255], [0, 255, 0, 255], [0, 0, 255, 255]]], dtype=np.uint8)
        self.assertEqual(scanner.overlays.rgb565(colors), struct.pack("<3H", 0xf800, 0x07e0, 0x001f))

    def test_host_scan_requires_wired_sync_and_leaves_wifi_alone(self):
        state = scanner.state
        with patch.multiple(scanner, storage_location=0, shutter_speed=10000,
                            _is_paired=MagicMock(return_value=True), ethernet_sync_ready=False,
                            _is_ethernet_up=MagicMock(return_value=True),
                            _show_ethernet_warning=MagicMock(), say_ready=MagicMock(),
                            RAW_DIRS_PATH=str(self.path.parent) + "/"), \
                patch.object(scanner.subprocess, "run") as run:
            with self.assertLogs(level="WARNING"):
                state.start_scan([1, 0, 0])
            self.assertFalse(state.scanning)
            scanner._end_transport.assert_called_with(scanner.Command.SCAN_REJECTED, self.token)
            scanner.ethernet_sync_ready = True
            scanner._is_ethernet_up.return_value = False
            with self.assertLogs(level="WARNING"):
                state.start_scan([1, 0, 0])
            self.assertFalse(state.scanning)
            scanner._is_ethernet_up.return_value = True
            with patch.object(state, "set_raws_path"):
                state.start_scan([1, 0, 0])
            self.assertTrue(state.scanning)
            state.stop_scan()
            self.assertFalse(any("nmcli" in c.args[0] for c in run.call_args_list))

    def test_legacy_menu_keeps_the_retired_slot_aligned(self):
        cmd = scanner.Command
        with patch.multiple(scanner, menu_mode=False, menu_selected=0,
                            MENU_ITEMS=scanner.MENU_GROUPS[scanner.Page.MAIN], remote_panel=None,
                            _show_menu_screen=MagicMock()):
            for count, last in ((0, "menu.item.factory-reset"), (12, "menu.item.remote")):
                self.send(cmd.MENU_ENTER, count)
                self.assertEqual(scanner.MENU_ITEMS[-1], last)
                self.send(cmd.MENU_NEXT)
                self.send(cmd.MENU_NEXT)
                self.assertIsNone(scanner.MENU_ITEMS[scanner.menu_selected])
                self.send(cmd.LEGACY_LATENCY_ENTER)
                scanner.tell_arduino.assert_called_with(cmd.LEGACY_LATENCY_EXIT)
                self.send(cmd.MENU_NEXT)
                self.assertEqual(scanner.MENU_ITEMS[scanner.menu_selected], "menu.item.filmend-sensor")

    def test_private_menu_follows_controller_and_never_mirrors_the_code(self):
        cmd = scanner.Command
        display = scanner.display
        display.controls.ready = True
        with patch.multiple(scanner, menu_mode=False, menu_selected=0,
                            MENU_ITEMS=scanner.MENU_GROUPS[scanner.Page.MAIN], remote_panel=None), \
                patch.object(scanner.overlays, "menu", return_value=np.zeros((8, 8, 4), dtype="u1")), \
                patch.object(scanner.monitor, "SAVED_CONTROL", self.path.parent / "remote.key"), \
                patch.object(scanner.monitor, "change_control", return_value="ab" * 32) as change, \
                patch("remote_panel._host", return_value="scanner.local"):
            self.send(cmd.MENU_ENTER, 0)
            self.send(cmd.MENU_PREV)
            self.assertEqual(scanner.MENU_ITEMS[scanner.menu_selected], "menu.item.factory-reset")
            self.send(cmd.MENU_ENTER, 11)
            self.assertEqual(len(scanner.MENU_ITEMS), 11)
            self.assertEqual(scanner.MENU_ITEMS[2], "menu.item.filmend-sensor")
            self.assertEqual(scanner.MENU_ITEMS[9], "menu.item.factory-reset")
            self.send(cmd.MENU_PREV)
            self.assertEqual(scanner.MENU_ITEMS[scanner.menu_selected], "menu.item.remote")
            self.assertTrue(display.controls.local_only)
            self.assertFalse(display.controls.press("forward", display.controls.ticket(display.context),
                                                    display.context))
            change.assert_not_called()
            self.send(cmd.REMOTE_ENTER)
            change.assert_called_once_with(display, True)
            self.assertEqual(scanner.remote_panel.page, "code")
            self.assertEqual(self.camera.set_overlay.call_args.args[0].shape, (480, 640, 4))
            self.assertIsNone(scanner.pending_overlay)
            self.assertEqual(display.mode, scanner.monitor.PRIVATE_SCREEN)
            self.assertIsNone(display.overlay)
            self.send(cmd.REMOTE_CANCEL)
            self.assertIsNone(scanner.remote_panel)
            self.assertEqual(display.mode, "Menu")
            self.assertEqual(display.overlay.shape, (8, 8, 4))

    def test_remote_requires_controller_support_and_stops_before_ready(self):
        controls = scanner.display.controls
        controls.enabled = True
        bus = MagicMock()
        with patch.multiple(scanner, create=True, arduino=bus, arduino_i2c_address=42,
                            _load_board_rev=MagicMock(return_value="N"), _save_board_rev=MagicMock()):
            self.send(scanner.Command.BOARD_REV, ord("F"))
            self.assertFalse(controls.ready)
            self.send(scanner.Command.BOARD_REV, ord("F") + (140 << 8), 115)
            self.assertTrue(controls.ready)
            scanner._save_board_rev.assert_not_called()
            scanner.display.screen()
            context = scanner.display.context
            self.assertTrue(controls.press("step", controls.ticket(context), context))
            self.assertTrue(scanner._send_remote_button())
            bus.write_i2c_block_data.assert_called_once_with(42, 140, [6, 249])
            self.assertFalse(scanner._send_remote_button())
            self.assertTrue(controls.press("stop", None, context))
            scanner.tell_arduino.reset_mock()
            scanner.say_ready()
            scanner.tell_arduino.assert_not_called()
            bus.write_i2c_block_data.assert_called_with(42, 140, [5, 250])

    def test_remote_wake_restores_camera_and_waits_for_controller(self):
        self.camera.capture_metadata.return_value.get_result.return_value = {"ScalerCrop": (0, 0, *scanner.FULL_RESOLUTION)}
        display = scanner.display
        controls = display.controls
        controls.enabled = controls.ready = True
        display.screen()
        self.assertTrue(controls.press("step", controls.ticket(display.context), display.context))
        with patch.multiple(scanner, sleep_mode=False, idle_since=1, last_sleep_toggle=0,
                            last_sleep_button_state=1, sleep_button_armed=True, GPIO=MagicMock(),
                            _load_board_rev=MagicMock(return_value="N")), \
                patch.object(scanner.subprocess, "run") as run, patch.object(scanner.threading, "Timer"):
            scanner.GPIO.input.return_value = 1
            scanner._enter_sleep_mode()
            self.assertFalse(controls.ready)
            self.assertEqual(display.mode, "Asleep")
            self.assertFalse(scanner._poll_sleep_button(100))
            self.assertTrue(controls.press("wake", controls.ticket(display.context), display.context))
            with patch("builtins.open", MagicMock()):
                self.assertTrue(scanner._poll_sleep_button(101))
            self.assertFalse(scanner.sleep_mode)
            self.assertIsNone(scanner.idle_since)
            self.assertFalse(scanner._poll_sleep_button(102))
            self.assertEqual(display.mode, "Waking up…")
            self.complete_setup()
            run.assert_any_call(["sudo", "systemctl", "start", "filmkorn-wake.service"], check=False)
            self.camera.start.assert_called_once()
            scanner.current_screen = "insert-film"
            scanner._set_overlay(np.zeros((8, 8, 4), dtype="u1"))
            self.assertFalse(controls.ready)
            self.send(scanner.Command.SET_INITVALUES, 500)
            scanner.tell_arduino.assert_any_call(scanner.Command.TELL_BOARD_REV)
            panel = [147, 1, 23, 0, 0, 0, 1, 0, 0, 0, 0, 7, 255]
            scanner.arduino.read_i2c_block_data.return_value = panel + [scanner.protocol.crc8(panel)]
            self.send(scanner.Command.BOARD_REV, ord("F") + (140 << 8), 115)
            self.assertTrue(controls.ready)
            self.assertFalse(scanner._send_remote_button())
            self.assertEqual([c.args[1] for c in scanner.arduino.write_i2c_block_data.call_args_list],
                             [143, 144, 148])

    def test_monitor_hides_pairing_and_skips_transport_frames(self):
        overlay = np.zeros((480, 640, 4), dtype="u1")
        with patch.object(scanner, "pairing_mode", True):
            scanner._set_overlay(overlay)
        self.camera.set_overlay.assert_called_with(overlay)
        self.assertIsNone(scanner.display.overlay)
        scanner.state.scanning = True
        scanner.clear_overlay()
        scanner.display.snapshot({})
        request = MagicMock()
        scanner._preview_frame(request)
        request.make_array.assert_not_called()
        scanner.state.scanning = False
        scanner.clear_overlay()
        scanner._preview_frame(request)
        request.make_array.assert_called_once_with("main")

    def test_click_follows_confirmed_steps_but_not_continuous_winding(self):
        cmd = scanner.Command
        display = scanner.display
        display.screen()
        controls = display.controls
        controls.ready = True
        for key in ("step", "back", "forward", "reverse"):
            ticket = controls.ticket(display.context)
            self.assertTrue(controls.press(key, ticket, display.context, ticket))
            self.assertTrue(scanner._send_remote_button())
            self.send(cmd.IDLE, 500, 1)
            self.send(cmd.IDLE, 500, 2)
            self.send(cmd.SET_EXP, 550, 2)
            controls.reset()
        self.assertEqual(display.advances, 2)

    def test_download_switches_sensor_and_restores_preview_even_on_failure(self):
        display = scanner.display
        display.controls.ready = True
        display.screen()
        scanner.state.flat_dng = b"saved flat"
        scanner.state.locked_pot = 501
        scanner.shutter_speed = 23000
        scanner.preview_zoom = 3
        self.camera.capture_metadata.return_value.get_result.return_value = {"ScalerCrop": (0, 0, *scanner.FULL_RESOLUTION)}
        self.camera.camera_configuration.return_value = self.config(scanner.FULL_RESOLUTION)
        req = self.camera.capture_request.return_value
        req.config = self.config()

        def metadata():
            self.now += 100_000_000
            return {"ExposureTime": 23000, "AnalogueGain": 1, "SensorTimestamp": self.now}

        req.get_metadata.side_effect = metadata
        for error in (None, ValueError("encoder failed")):
            job = display.controls.request_frame("2k", display.controls.ticket(display.context), display.context)
            with patch.object(scanner.scan_dng, "encode", return_value=b"dng", side_effect=error), \
                    patch.object(scanner.logging, "exception") as log:
                self.send(scanner.Command.IDLE)
                self.assertEqual(log.called, error is not None)
            self.assertTrue(job.done.is_set())
            self.assertEqual(job.data, None if error else b"dng")
            self.assertEqual([c.args[0]["raw"]["size"] for c in self.camera.configure.call_args_list],
                             [(2028, 1520), scanner.FULL_RESOLUTION])
            self.camera.configure.reset_mock()
            self.assertEqual(scanner.preview_zoom, 3)
            self.assertEqual(scanner.state.flat_dng, b"saved flat")
            self.assertEqual(scanner.state.locked_pot, 501)
            self.assertEqual(scanner.shutter_speed, 23000)
            self.assertFalse(self.path.exists())
            self.assertEqual(display.advances, 0)
        self.assertEqual(req.release.call_count, 2)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_download_from_focus_rejects_stale_gain_shutter_and_time(self):
        scanner.shutter_speed = 300
        scanner.preview_zoom = 6
        for kind, size, stale, settled in (("2k", scanner.HALF_RESOLUTION, 493, 296),
                                           ("4k", scanner.FULL_RESOLUTION, 497, 276)):
            self.camera.camera_configuration.return_value = self.config(size)
            requests = [MagicMock(config=self.config(size)) for _ in range(4)]
            cutoff = self.now
            for req, speed, gain, stamp in zip(requests, (settled, stale, settled, settled),
                                                (1, 1, 1.01, 1), (cutoff, None, None, None)):
                def metadata(speed=speed, gain=gain, stamp=stamp):
                    self.now += 100_000_000
                    return dict(ExposureTime=speed, AnalogueGain=gain, SensorTimestamp=stamp or self.now)

                req.get_metadata.side_effect = metadata
            self.camera.capture_request.side_effect = requests
            with patch.object(scanner.scan_dng, "encode", return_value=b"dng") as encode:
                self.assertEqual(scanner._download_frame(kind), b"dng")
                encode.assert_called_once_with(requests[-1], size)
            self.assertEqual(scanner.preview_zoom, 6)
            for req in requests:
                req.release.assert_called_once()

    def test_temporary_download_uses_the_selected_sensor_timing(self):
        scanner.current_resolution_switch = 0
        scanner.shutter_speed = 4209
        self.camera.capture_metadata.return_value.get_result.return_value = {"ScalerCrop": (0, 0, *scanner.FULL_RESOLUTION)}
        self.camera.camera_configuration.return_value = self.config(scanner.FULL_RESOLUTION)
        self.camera.camera_controls = {"ExposureTime": (60, 500000, None)}
        req = MagicMock(config=self.config(scanner.HALF_RESOLUTION))
        self.camera.capture_request.return_value = req

        def metadata():
            self.now += 100_000_000
            return dict(ExposureTime=4186, AnalogueGain=1, SensorTimestamp=self.now)

        req.get_metadata.side_effect = metadata
        with patch.object(scanner.scan_dng, "encode", return_value=b"dng") as encode:
            self.assertEqual(scanner._download_frame("2k"), b"dng")
            encode.assert_called_once_with(req, scanner.HALF_RESOLUTION)
        self.assertEqual(scanner.shutter_speed, 4209)
        self.assertEqual(self.camera.camera_configuration()["raw"]["size"], scanner.FULL_RESOLUTION)

    def test_jpeg_waits_for_auto_colour_then_restores_scan_settings(self):
        preview = self.camera.camera_configuration.return_value
        preview["transform"] = "scanner"
        scanner.preview_zoom = 1
        scanner.shutter_speed = 23000
        scanner.awb_stored_idx = scanner.AWB_OFF
        scanner.state.flat_dng = b"saved flat"
        scanner.state.locked_pot = 501
        request = self.camera.capture_request.return_value
        request.config = {"use_case": "still"}
        scanner.raw_preview = MagicMock()
        scanner._preview_frame(request)
        scanner.raw_preview.draw.assert_not_called()
        request.get_metadata.side_effect = [
            {"ExposureTime": 5000, "AnalogueGain": 2, "ColourGains": (red, 1.5)}
            for red in [1.0] * 7 + [1.4] * 4]
        request.make_image.return_value = Image.new("RGB", (32, 24))
        data = scanner._download_frame("jpg")
        self.assertTrue(data.startswith(b"\xff\xd8"))
        options = self.camera.create_still_configuration.call_args.kwargs
        self.assertTrue(options["controls"]["AeEnable"])
        self.assertTrue(options["controls"]["AwbEnable"])
        self.assertEqual(options["transform"], "scanner")
        self.assertEqual(options["main"]["size"], (2028, 1520))
        self.assertEqual(request.release.call_count, 11)
        self.camera.switch_mode.assert_called_with(preview, wait=False)
        self.assertFalse(self.controls["AeEnable"])
        self.assertEqual(self.controls["ExposureTime"], 23000)
        self.assertEqual(scanner.state.locked_pot, 501)
        self.assertEqual(scanner.state.flat_dng, b"saved flat")
        self.assertEqual(scanner.awb_stored_idx, scanner.AWB_OFF)

    def test_mode_timeout_still_restores_preview(self):
        preview = self.camera.camera_configuration.return_value
        preview["transform"] = "scanner"
        jobs = self.camera.switch_mode.return_value
        jobs.get_result.side_effect = [TimeoutError(), preview]
        with self.assertRaises(TimeoutError):
            scanner._download_frame("jpg")
        self.camera.switch_mode.assert_called_with(preview, wait=False)
        self.assertEqual(jobs.get_result.call_args_list, [call(timeout=2.5)] * 2)
        self.camera.capture_request.assert_not_called()
        self.assertTrue(scanner.camera_running)

    def test_wake_timeout_closes_preview_and_disables_controls(self):
        self.camera.capture_metadata.return_value.get_result.side_effect = TimeoutError()
        with patch.multiple(scanner, sleep_mode=True, preview_started=False, camera_running=False,
                            no_camera=False, idle_since=None, _show_tty_warning=MagicMock()), \
                patch.object(scanner.subprocess, "run", return_value=MagicMock(returncode=0)), self.assertLogs(level="ERROR"):
            scanner._exit_sleep_mode()
            self.camera.capture_metadata.assert_called_once_with(wait=False)
            self.camera.capture_metadata.return_value.get_result.assert_called_once_with(timeout=2.5)
            self.camera.close.assert_called_once()
            self.assertTrue(scanner.no_camera)
            self.assertTrue(scanner.state.needs_setup)
            self.assertFalse(scanner.display.controls.ready)
            self.assertEqual(scanner.current_screen, "no-camera-connected")

    def test_failed_jpeg_restores_focus_zoom(self):
        self.camera.camera_configuration.return_value["transform"] = "scanner"
        scanner.preview_zoom = 3
        self.camera.capture_request.return_value.get_metadata.side_effect = RuntimeError("no metadata")
        with self.assertRaises(RuntimeError):
            scanner._download_frame("jpg")
        self.camera.capture_request.return_value.release.assert_called_once()
        self.camera.switch_mode.assert_called_with(self.camera.camera_configuration.return_value, wait=False)
        self.assertEqual(self.controls["ScalerCrop"], scanner._centred_crop(3))

    def test_stop_cancels_download_during_first_unusable_request(self):
        job = scanner.monitor.FrameDownload("2k", scanner.display.context)
        req = self.camera.capture_request.return_value
        req.config = self.config()
        req.get_metadata.side_effect = lambda: job.done.set() or {}
        scanner.preview_zoom = 1
        scanner.shutter_speed = 10000
        with self.assertRaises(TimeoutError):
            scanner._download_frame("2k", job)
        req.release.assert_called_once()
        self.camera.capture_request.assert_called_once()

    def test_cancel_during_camera_wait_releases_late_request_once(self):
        download = scanner.monitor.FrameDownload("2k", scanner.display.context)
        job = self.camera.capture_request.return_value
        late = MagicMock()

        def wait(timeout=None):
            if timeout is None:
                return late
            self.assertLessEqual(timeout, .1)
            download.done.set()
            raise TimeoutError()

        job.get_result.side_effect = wait
        with patch.object(scanner.threading, "Thread") as worker, patch.object(scanner, "_send_remote_button") as send:
            with self.assertRaisesRegex(TimeoutError, "cancelled"):
                capture_before(download.created + 10, download)
            send.assert_called_once_with(stop_only=True)
            worker.return_value.start.assert_called_once()
            worker.call_args.kwargs["target"](*worker.call_args.kwargs["args"])
        late.release.assert_called_once()

    def test_failed_restore_closes_camera_and_blocks_private_menu(self):
        scanner.preview_zoom = 1
        self.camera.camera_configuration.return_value["transform"] = "scanner"
        self.camera.switch_mode.side_effect = [MagicMock(), RuntimeError("restore")]
        self.camera.capture_request.return_value.get_metadata.side_effect = RuntimeError("sensor")
        with patch.multiple(scanner, no_camera=False, idle_since=None, _show_tty_warning=MagicMock(),
                            menu_mode=True, RemotePanel=MagicMock()):
            with self.assertRaisesRegex(RuntimeError, "restore"):
                scanner._download_frame("jpg")
            self.camera.close.assert_called_once()
            self.assertTrue(scanner.no_camera)
            self.assertFalse(scanner.camera_running)
            self.assertIsNotNone(scanner.idle_since)
            scanner.shutter_speed = 10000
            scanner.set_lamp_on()
            self.assertEqual(scanner.preview_zoom, 0)
            self.assertEqual(scanner.current_screen, "no-camera-connected")
            scanner._remote_menu(scanner.Command.REMOTE_ENTER)
            scanner.RemotePanel.assert_not_called()

    def test_empty_gate_then_film_sequence(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.send(cmd.IDLE)
        self.gate_frame().pack_dng.assert_not_called()  # Lamp warming up.
        self.arm_gate()
        manual = scanner.shutter_speed
        self.assertEqual(self.controls["ExposureTime"], 10_000)
        for bad in (dict(gain=2), dict(exposure=manual)):
            self.gate_frame(**bad).pack_dng.assert_not_called()
            self.assertIsNone(scanner.state.flat_capture.next_shutter)
        self.gate_frame(edge=4095).pack_dng.assert_not_called()
        self.send(cmd.IDLE)
        self.assertEqual(self.controls["ExposureTime"], 5_000)
        self.gate_frame(level=2060).pack_dng.assert_not_called()
        self.send(cmd.IDLE)
        self.assertEqual(self.controls["ExposureTime"], 9_400)
        self.assertEqual(scanner.shutter_speed, manual)
        self.confirm_gate().pack_dng.assert_called_once()
        self.send(cmd.IDLE)
        self.assertEqual(self.controls["ExposureTime"], manual)
        self.assertFalse(self.path.exists())
        flat = scanner.state.flat_dng
        self.assertIn(b"Filmkorn Technical RGB v1", flat[:4096])
        self.gate_frame().pack_dng.assert_not_called()
        self.send(cmd.SHOW_READY_TO_SCAN)
        self.send(cmd.Z3_1)
        self.send(cmd.Z1_1)
        self.send(cmd.LAMP_OFF)
        self.assertIs(scanner.state.flat_dng, flat)
        with patch.multiple(scanner, RAW_DIRS_PATH=str(self.path.parent) + "/", storage_location=1,
                            usb_volume=lambda root: "1234"), \
                patch.object(scanner.os.path, "ismount", return_value=True), \
                patch.object(scanner.scan_transfer.Destination, "_query",
                             side_effect=lambda action, name, roll_id: json.dumps([name, "usb:1234"])):
            self.send(cmd.START_SCAN)
        self.path = next(self.path.parent.glob("*/00000000.dng"))
        self.assertEqual(self.path.read_bytes(), flat)
        self.assertIsNone(scanner.state.flat_dng)
        self.camera.capture_request.assert_not_called()
        film = fixture(model="RaspberryPi imx477")[0][:-1] + b"\x00"
        request = self.camera.capture_request.return_value
        request.pack_dng.return_value = film
        self.settled_camera(request)
        scanner.display.snapshot({})
        for number in (1, 2):
            self.send(cmd.SHOOT_RAW, number - 1)
            self.assertEqual(self.path.with_name(f"{number:08d}.dng").read_bytes()[-1], 0)
        self.assertIs(scanner.display.frame, request.make_array.return_value)
        self.assertEqual(self.path.read_bytes(), flat)
        self.assertEqual(scanner.state.roll.next_frame, 3)

    def settled_camera(self, request):
        clock = patch.object(scanner.time, "monotonic_ns")
        clock.start().side_effect = iter(range(0, 100_000_000_000, 1_000_000_000))
        self.addCleanup(clock.stop)
        request.config = self.config()
        request.get_metadata.side_effect = lambda: {
            "ExposureTime": scanner.shutter_speed, "AnalogueGain": 1,
            "SensorTimestamp": scanner.time.monotonic_ns(),
        }

    def test_first_row_must_start_after_settling_even_when_delivery_is_late(self):
        scanner.current_resolution_switch = 1
        for speed in (300, 10_000, 10_001, 44_416, 500_000):
            scanner.shutter_speed = speed
            scanner.state.roll.exposure = None
            stop = 5_000_000_000
            stamp = stop + scanner.FILM_SETTLE_NS + speed * 1000
            requests = [MagicMock() for _ in range(5)]
            for req, ts, exp in zip(requests, (stop - 1, stamp - 1, stamp, stamp, stamp),
                                    (speed, speed, speed + 1, speed * 2 + 200, speed)):
                req.get_metadata.return_value = {"SensorTimestamp": ts, "ExposureTime": exp, "AnalogueGain": 1}
            self.camera.capture_request.side_effect = requests
            with patch.object(scanner.time, "monotonic_ns", return_value=stop + 2_000_000_000):
                self.assertIs(scanner._capture_settled(stop), requests[-1])
            for req in requests[:-1]:
                req.release.assert_called_once()
            requests[-1].release.assert_not_called()

    def test_roll_rejects_wrong_gain_and_pins_measured_shutter(self):
        for mode, speed, measured, stale in ((1, 300, 296, 490), (0, 300, 276, 490),
                                             (1, 500000, 499998, 480000), (0, 500000, 499991, 480000)):
            scanner.current_resolution_switch = mode
            scanner.shutter_speed = speed
            scanner.state.roll.exposure = None
            requests = []
            for actual, gain in ((stale, 1), (measured, 4), (measured, None), (measured, 1),
                                 (measured - 1, 1), (measured, 1)):
                req = MagicMock()
                req.get_metadata.return_value = dict(ExposureTime=actual, SensorTimestamp=self.now,
                                                     AnalogueGain=gain, DigitalGain=1.5)
                requests.append(req)
            queue = requests[:4] + ([MagicMock()] if mode == 0 else []) + requests[4:]
            if mode == 0:
                queue.insert(0, MagicMock())
            self.camera.capture_request.side_effect = queue
            for expected in (requests[3], requests[5]):
                accepted = scanner._capture_settled(0)
                self.assertIs(accepted, expected)
                accepted.release()
            for req in queue:
                req.release.assert_called_once()

    def test_capture_accepts_only_the_measured_skipped_line_on_known_modes(self):
        # IMX477 readings from the 16 mm scanner, including a lock saved in 4K.
        for mode, minimum, requested, measured in ((1, 60, 4209, 4186), (1, 60, 300, 273),
                                                    (1, 60, 531, 515), (1, 60, 1113, 1092),
                                                    (0, 114, 344, 314), (0, 114, 18957, 18914)):
            with self.subTest(mode=mode, requested=requested):
                scanner.current_resolution_switch = mode
                scanner.state.roll.exposure = None
                scanner.shutter_speed = requested
                self.camera.camera_controls = {"ExposureTime": (minimum, 500000, None)}
                requests = [MagicMock() for _ in range(1 - mode)]
                for actual, gain in ((measured - 1, 1), (measured + 1, 1), (measured, 2), (measured, 1)):
                    req = MagicMock()
                    req.get_metadata.return_value = dict(ExposureTime=actual, AnalogueGain=gain,
                                                         SensorTimestamp=self.now)
                    requests.append(req)
                self.camera.capture_request.side_effect = requests
                self.assertIs(scanner._capture_settled(0), requests[-1])
                self.assertEqual(scanner.state.roll.exposure, measured)
                for rejected in requests[:-1]:
                    rejected.release.assert_called_once()
                self.assertIsNone(raw_histogram.settled_exposure(
                    requests[-1].get_metadata(), scanner._raw_size(), requested, 0, minimum_us=minimum + 1))

    def test_persistent_gain_error_stops_before_save_or_advance(self):
        scanner.shutter_speed = 300
        scanner.state.scanning = True
        scanner.state.roll.sequence = 1
        req = self.camera.capture_request.return_value
        req.get_metadata.side_effect = lambda: self._bad_gain_frame()
        with self.assertLogs(level="ERROR"), patch.object(scanner, "RAW_DIRS_PATH", str(self.path.parent)):
            self.send(scanner.Command.SHOOT_RAW, 1)
        req.pack_dng.assert_not_called()
        self.assertEqual(req.release.call_count, 12)
        self.assertFalse(scanner.state.scanning)
        self.assertEqual(scanner.state.roll.next_frame, 0)
        scanner._end_transport.assert_any_call(scanner.Command.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def _bad_gain_frame(self):
        self.now += 100_000_000
        return dict(ExposureTime=296, SensorTimestamp=self.now, AnalogueGain=2)

    def test_discard_count_by_resolution_and_warmup(self):
        scanner.shutter_speed = 5000
        for mode, warmup, minimum in ((0, False, 1), (1, False, 0),
                                      (0, True, 5), (1, True, 5)):
            scanner.current_resolution_switch = mode
            scanner.state.roll.warmup_needed = warmup
            req = MagicMock()
            req.get_metadata.return_value = {"SensorTimestamp": 100_000_000, "ExposureTime": 5000, "AnalogueGain": 1}
            self.camera.capture_request.return_value = req
            self.assertIs(scanner._capture_settled(0), req)
            self.assertEqual(req.release.call_count, minimum)
            self.assertFalse(scanner.state.roll.warmup_needed)

    def test_missing_or_future_timestamps_stop_without_advancing(self):
        scanner.current_resolution_switch = 0
        state = scanner.state
        scanner.shutter_speed = 44_416
        state.scanning = True
        state.roll.sequence = 1
        req = self.camera.capture_request.return_value
        req.get_metadata.side_effect = [{}, {"ExposureTime": 44_416, "SensorTimestamp": 10**22}] * 6
        with self.assertLogs(level="ERROR"), patch.object(scanner, "RAW_DIRS_PATH", str(self.path.parent)):
            self.send(scanner.Command.SHOOT_RAW, 1)
        self.assertEqual(req.release.call_count, 13)
        req.pack_dng.assert_not_called()
        self.assertFalse(state.scanning)
        scanner._end_transport.assert_any_call(scanner.Command.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_lost_ready_and_repeated_shot_across_sequence_wrap(self):
        cmd = scanner.Command
        state = scanner.state
        self.send(cmd.SET_INITVALUES, 450)
        state.set_raws_path = MagicMock()
        write = scanner.arduino.write_i2c_block_data
        write.side_effect = [OSError(121, "lost"), None, OSError(121, "lost"), None]
        with self.assertLogs(level="WARNING"):
            self.send(cmd.START_SCAN, 65535)
            self.send(cmd.START_SCAN, 65535)
        state.set_raws_path.assert_called_once()
        scanner.sleep.assert_called_once()
        self.assertAlmostEqual(scanner.sleep.call_args.args[0], 1.0, delta=0.05)
        scanner.sleep.reset_mock()
        request = self.camera.capture_request.return_value
        self.settled_camera(request)
        with patch.object(scanner, "save_scan_dng") as save, self.assertLogs(level="WARNING"):
            self.send(cmd.SHOOT_RAW, 65535)
            self.send(cmd.SHOOT_RAW, 65535)
            self.send(cmd.SHOOT_RAW, 1)  # Future shot.
            self.send(cmd.SHOOT_RAW, 65534)  # Stale shot.
        save.assert_called_once()
        self.assertEqual(scanner.display.advances, 1)
        self.assertEqual(state.roll.next_frame, 2)
        self.assertEqual(state.roll.sequence, 0)
        scanner.sleep.assert_not_called()
        token = [0x78, 0x56, 0x34, 0x12]
        first = call(42, 141, token + [255, 255, scanner.protocol.crc8([141] + token + [255, 255])])
        second = call(42, 141, token + [0, 0, scanner.protocol.crc8([141] + token + [0, 0])])
        self.assertEqual(write.call_args_list, [first, first, second, second])

    def test_film_contents_saves_last_frame_before_stop_and_ignores_retries(self):
        state = scanner.state
        cmd = scanner.Command
        queue = Path(scanner.RAW_DIRS_PATH)
        state.set_raws_path = MagicMock()
        state.roll.path_pattern = str(queue / "{:08d}.dng")
        request = self.camera.capture_request.return_value
        self.settled_camera(request)
        request.pack_dng.return_value = fixture(model="RaspberryPi imx477")[0]
        raw = np.zeros((1520, 2048), dtype="<u2")
        raw[1::2, ::2] = 4095
        request.raw = raw.view("u1")
        with patch.object(scanner, "filmend_stored_idx", 3), \
                patch.object(scanner, "gate_clipped", wraps=raw_histogram.gate_clipped) as meter:
            self.send(cmd.START_SCAN, 65534)
            state.roll.next_frame = 2451
            self.send(cmd.SHOOT_RAW, 65534)
            meter.assert_not_called()
            self.send(cmd.SHOOT_RAW, 65535)
            self.send(cmd.SHOOT_RAW, 65535)
            self.assertEqual(meter.call_count, 1)
            self.assertEqual(state.roll.empty_frames, 1)
            for _ in range(48):
                self.assertFalse(state.roll.frame_saved(empty_gate=True))
            self.assertEqual(state.roll.next_frame, 2501)
            scanner.arduino.reset_mock()
            self.send(cmd.SHOOT_RAW, state.roll.sequence)
        self.assertTrue((queue / "00002501.dng").exists())
        self.assertEqual(meter.call_count, 2)
        self.assertFalse(state.scanning)
        self.assertTrue(state.transfer.draining)
        scanner._end_transport.assert_called_once_with(cmd.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_film_contents_needs_both_thresholds_on_the_same_roll(self):
        roll = scanner.Roll()
        roll.begin(0)
        for _ in range(2500):
            self.assertFalse(roll.frame_saved(empty_gate=True))
        self.assertFalse(roll.frame_saved(empty_gate=False))
        for _ in range(49):
            self.assertFalse(roll.frame_saved(empty_gate=True))
        self.assertFalse(roll.frame_saved(empty_gate=False))
        for _ in range(49):
            self.assertFalse(roll.frame_saved(empty_gate=True))
        self.assertTrue(roll.frame_saved(empty_gate=True))
        roll.begin(123)
        self.assertEqual(roll.empty_frames, 0)
        self.assertFalse(roll.check_film_contents())

    def test_only_film_contents_measures_scan_frames(self):
        request = MagicMock(config=self.config())
        request.pack_dng.return_value = fixture(model="RaspberryPi imx477")[0]
        scanner.state.roll.next_frame = 10001
        with patch.object(scanner, "gate_clipped") as meter, patch.object(scanner.scan_dng, "write"):
            for mode in (0, 1, 2):
                with patch.object(scanner, "filmend_stored_idx", mode):
                    self.assertFalse(scanner.save_scan_dng(request, self.path))
            meter.assert_not_called()

    def test_poll_retries_damaged_scan_packets(self):
        scanner.state.scanning = True
        read = scanner.arduino.read_i2c_block_data
        for cmd in (5, 8, 9):
            valid = [cmd, 7, 42, scanner.protocol.crc8([cmd, 7, 42]), cmd ^ 255]
            read.side_effect = [OSError(5, "lost"), valid[:2], valid[:4] + [cmd],
                                [cmd, 6, *valid[2:]], valid]
            with patch.object(scanner.errno, "EREMOTEIO", 121, create=True), self.assertLogs(level="WARNING"):
                self.assertEqual(scanner.ask_arduino(), valid[:4])
            self.assertEqual(scanner.sleep.call_args_list, [call(t) for t in (.01, .02, .04, .08)])
            scanner.sleep.reset_mock()

    def test_stop_wins_at_scan_watchdog_deadline(self):
        cmd = scanner.Command
        with patch.object(scanner.state, "set_raws_path"), patch.object(scanner.time, "monotonic") as clock:
            clock.return_value = 100
            self.send(cmd.START_SCAN, 1)
            self.assertTrue(scanner.state.scanning)
            clock.return_value = 115
            self.send(cmd.STOP_SCAN, 1)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_called_once_with(cmd.ACK_STOP, self.token)

    def test_missing_polls_do_not_extend_the_scan_watchdog(self):
        cmd = scanner.Command
        with patch.object(scanner.state, "set_raws_path"), patch.object(scanner.time, "monotonic") as clock:
            clock.return_value = 100
            self.send(cmd.START_SCAN, 1)
            with patch.object(scanner, "ask_arduino", return_value=None):
                clock.return_value = 114.999
                scanner.loop()
                self.assertTrue(scanner.state.scanning)
                clock.return_value = 115
                with self.assertLogs(level="ERROR"):
                    scanner.loop()
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_called_once_with(cmd.ABORT_SCAN, self.token)
        scanner.show_screen.assert_called_with("transport-error")

    def test_watchdog_and_remote_stop_during_retry(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 450)
        scanner.state.set_raws_path = MagicMock()
        self.send(cmd.START_SCAN, 4711)
        write = scanner.arduino.write_i2c_block_data
        ready = write.call_args
        with patch.object(scanner.state.roll, "idle_since", scanner.time.monotonic() - 4), self.assertLogs(level="WARNING"):
            self.send(cmd.IDLE)
        self.assertEqual(write.call_args_list, [ready, ready])
        controls = scanner.display.controls
        controls.ready = True
        self.assertTrue(controls.press("stop", None, scanner.display.context))
        write.side_effect = [OSError(121, "lost"), None]
        with self.assertLogs(level="WARNING"):
            self.send(cmd.START_SCAN, 4711)
            self.send(cmd.START_SCAN, 4711)
        stop = call(42, 140, [5, 250])
        self.assertEqual(write.call_args_list, [ready, ready, stop, stop])
        with patch.object(scanner, "set_lamp_off") as off:
            self.send(cmd.STOP_SCAN, 4711)
            self.send(cmd.STOP_SCAN, 4711)
            off.assert_called_once()
        self.assertEqual(scanner._end_transport.call_args_list[-2:], [call(cmd.ACK_STOP, self.token)] * 2)
        self.send(cmd.SHOOT_RAW, 4711)
        self.camera.capture_request.assert_not_called()
        self.assertFalse(scanner.state.scanning)
        self.assertFalse(scanner.state.roll.stop_requested)

    def complete_setup(self):
        self.assertTrue(scanner.state.needs_setup)
        replies = []
        for flags, token, duty, mode in [(0, 0, 100, 0), (0, 23, 174, 1), (1, 23, 174, 1)]:
            data = list(struct.pack("<BBBBIHH", 142, flags, duty, mode, token, 0, 0))
            replies.append(data + [scanner.protocol.crc8(data)])
        panel = [147, 1, 23, 0, 0, 0, 0, 0, 0, 0, 82, 7, 255]
        replies.insert(2, panel + [scanner.protocol.crc8(panel)])
        with patch.multiple(scanner, _read_transport_status=read_status, filmend_stored_idx=1,
                            _load_motor_calib=lambda: 174), \
                patch.object(scanner.secrets, "randbelow", return_value=22), \
                patch.object(scanner.arduino, "read_i2c_block_data", side_effect=replies):
            scanner.loop()
        self.assertFalse(scanner.state.needs_setup)
        packet = [143, 23, 0, 0, 0, 174, 1]
        scanner.arduino.write_i2c_block_data.assert_any_call(42, 143, packet[1:] + [scanner.protocol.crc8(packet)])
        scanner.tell_arduino.assert_called_with(scanner.Command.TELL_INITVALUES)

    def test_reset_stops_scan_and_bad_readback_never_arms(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 2)
        scanner.arduino.reset_mock()
        wrong = scanner.TransportStatus(0, 100, 0, 23, 0, 0)
        with patch.multiple(scanner, _read_transport_status=lambda: wrong, filmend_stored_idx=1,
                            _load_motor_calib=lambda: 174), \
                patch.object(scanner.secrets, "randbelow", return_value=22), self.assertLogs(level="ERROR"):
            self.send(scanner.Command.NEEDS_SETUP)
        self.assertFalse(scanner.state.scanning)
        self.assertIsNone(scanner.state.transfer.scan_lock)
        self.assertEqual([c.args[1] for c in scanner.arduino.write_i2c_block_data.call_args_list], [143]*3)
        self.complete_setup()

    def test_new_roll_with_repeated_start_number_never_appends(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 2)
        old = self.token
        self.token += 1
        with self.assertLogs(level="ERROR"):
            self.send(scanner.Command.START_SCAN, 2)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_has_calls([call(scanner.Command.ABORT_SCAN, old),
                                                 call(scanner.Command.SCAN_REJECTED, self.token)])
        scanner.arduino.write_i2c_block_data.assert_called_once()

    def test_abort_retries_with_same_token_and_stops_on_new_roll(self):
        active = self.controller_status()
        replies = [active, active._replace(token=self.token + 1)]
        with patch.object(scanner, "_read_transport_status", side_effect=replies), self.assertLogs(level="WARNING"):
            write = scanner.arduino.write_i2c_block_data
            write.side_effect = [OSError("dropped"), None]
            self.assertTrue(end_transport(scanner.Command.ABORT_SCAN, self.token))
        payload = list(struct.pack("<I", self.token))
        self.assertEqual(write.call_args_list, [call(42, 145, payload + [scanner.protocol.crc8([145] + payload)])]*2)

    def test_idle_repairs_lost_knob_sample_and_start_checks_again(self):
        self.send(scanner.Command.SET_EXP, 500)
        self.assertEqual(scanner.shutter_speed, 11227)
        self.send(scanner.Command.IDLE, 507, 1)
        self.assertEqual(scanner.shutter_speed, 11227)
        self.send(scanner.Command.IDLE, 800, 1)
        self.assertEqual(scanner.shutter_speed, 98671)
        scanner.state.set_raws_path = MagicMock()
        with patch.object(scanner, "_read_transport_status", return_value=self.controller_status()._replace(pot=500)):
            self.send(scanner.Command.START_SCAN, 1)
        self.assertTrue(scanner.state.scanning)
        self.assertEqual(scanner.shutter_speed, 11227)

    def test_shutdown_during_save_never_advances(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 3)
        self.settled_camera(self.camera.capture_request.return_value)
        with patch.object(scanner, "shutting_down", False), \
                patch.object(scanner, "save_scan_dng", side_effect=lambda *a: setattr(scanner, "shutting_down", True)):
            self.send(scanner.Command.SHOOT_RAW, 3)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_called_once()

    def test_remote_stop_during_flat_write_prevents_first_advance(self):
        controls = scanner.display.controls
        controls.ready = True
        scanner.state.set_raws_path = MagicMock()
        scanner.state.flat_dng = b"reference"

        def write_flat(path, data):
            self.assertTrue(controls.press("stop", None, scanner.display.context))

        with patch.object(scanner.scan_dng, "write", write_flat):
            self.send(scanner.Command.START_SCAN, 3)
        scanner.arduino.write_i2c_block_data.assert_called_once_with(42, 140, [5, 250])
        self.assertTrue(scanner.state.roll.stop_requested)
        self.send(scanner.Command.STOP_SCAN, 3)
        self.assertFalse(scanner.state.scanning)

    def test_transfer_conflict_during_capture_prevents_next_advance(self):
        cmd = scanner.Command
        queue = Path(scanner.RAW_DIRS_PATH)
        scanner.state.set_raws_path = MagicMock()
        scanner.state.roll.path_pattern = str(queue / "{:08d}.dng")
        self.send(cmd.START_SCAN, 3)
        request = self.camera.capture_request.return_value
        self.settled_camera(request)
        request.pack_dng.return_value = fixture(model="RaspberryPi imx477")[0]
        with patch.object(scanner.display, "capture",
                          side_effect=lambda r: (queue / scanner.scan_transfer.CONFLICT).touch()):
            self.send(cmd.SHOOT_RAW, 3)
        self.assertTrue((queue / "00000001.dng").is_file())
        self.assertTrue(scanner.state.transfer.draining)
        self.assertIsNotNone(scanner.state.transfer.scan_lock)
        scanner._end_transport.assert_called_once_with(cmd.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_called_once()
        scanner.show_screen.assert_called_with("roll-conflict")
        scanner._poll_transfer()
        self.assertEqual(scanner.state.transfer.pending_count, 1)

    def test_camera_control_error_aborts(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 3)
        self.camera.set_controls.side_effect = RuntimeError("offline")
        with self.assertLogs(level="ERROR"):
            self.send(scanner.Command.SHOOT_RAW, 3)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)
        self.camera.capture_request.assert_not_called()

    def test_stop_during_exposure_needs_verified_lamp(self):
        for lit in (False, True):
            scanner.state.set_raws_path = MagicMock()
            self.send(scanner.Command.START_SCAN, 1)
            scanner.arduino.reset_mock()
            status = self.controller_status()._replace(flags=13 if lit else 9)
            request = MagicMock()
            with patch.object(scanner, "_read_transport_status", return_value=status), \
                    patch.object(scanner, "_capture_settled", return_value=request), \
                    patch.object(scanner, "save_scan_dng") as save, self.assertLogs(level="INFO"):
                self.send(scanner.Command.SHOOT_RAW, 1)
            self.assertEqual(save.call_count, int(lit))
            request.release.assert_called_once()
            self.assertFalse(scanner.state.scanning)
            scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_camera_timeout_releases_late_buffer_and_aborts(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 1)
        job = self.camera.capture_request.return_value
        late = MagicMock()
        job.get_result.side_effect = [TimeoutError(), late]
        with patch.object(scanner, "_capture_before", capture_before), \
                patch.object(scanner.threading, "Thread") as worker, self.assertLogs(level="ERROR"):
            self.send(scanner.Command.SHOOT_RAW, 1)
            worker.return_value.start.assert_called_once()
            worker.call_args.kwargs["target"](*worker.call_args.kwargs["args"])
        self.assertLessEqual(job.get_result.call_args_list[0].kwargs["timeout"], 4.5)
        late.release.assert_called_once()
        late.pack_dng.assert_not_called()
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)
        self.assertFalse(scanner.state.scanning)

    def test_timeout_does_not_stack_requests_on_a_stalled_camera(self):
        job = self.camera.capture_request.return_value
        job.get_result.side_effect = TimeoutError()
        with patch.object(scanner.threading, "Thread") as worker:
            for _ in range(10):
                with self.assertRaises(TimeoutError):
                    capture_before(scanner.time.monotonic() + 1)
            self.camera.capture_request.assert_called_once()
            worker.return_value.start.assert_called_once()
            worker.return_value.is_alive.return_value = False
            job.get_result.side_effect = None
            self.assertIs(capture_before(scanner.time.monotonic() + 1), job.get_result.return_value)

    def test_one_gb_pi_queue_pauses_and_resumes_at_whole_frames(self):
        info = SimpleNamespace(f_frsize=4096, f_blocks=384 * 1024**2 // 4096)
        with patch.object(scanner.os, "statvfs", return_value=info):
            for frame_bytes, pause, resume in ((18_496_128, 11, 5), (4_624_608, 44, 21)):
                with self.subTest(frame_bytes=frame_bytes):
                    blocks = (frame_bytes + info.f_frsize - 1) // info.f_frsize
                    for count, ready in ((pause - 1, True), (pause, False),
                                         (resume + 1, False), (resume, True)):
                        info.f_bavail = info.f_blocks - 1 - count * blocks  # One block for the roll marker.
                        if scanner.state.roll.disk_wait:
                            scanner.state.roll.disk_wait.next_check = 0
                        self.assertEqual(disk_space(), ready)

    def test_small_disk_pauses_before_first_step_resumes_and_handles_stop(self):
        scanner.state.set_raws_path = MagicMock()
        info = MagicMock(f_frsize=1, f_bavail=90_000_000, f_blocks=256 * 1024**2)
        write = scanner.arduino.write_i2c_block_data
        with patch.object(scanner, "check_available_disk_space", disk_space), \
                patch.object(scanner.os, "statvfs", return_value=info):
            self.send(scanner.Command.START_SCAN, 1)
            write.assert_not_called()
            self.assertTrue(scanner.state.scanning)
            info.f_bavail = 230_000_000
            scanner.state.roll.disk_wait.next_check = 0
            self.send(scanner.Command.START_SCAN, 1)
            write.assert_called_once()
            info.f_bavail = 90_000_000
            self.settled_camera(self.camera.capture_request.return_value)
            with patch.object(scanner, "save_scan_dng") as save:
                self.send(scanner.Command.SHOOT_RAW, 1)
                self.send(scanner.Command.SHOOT_RAW, 1)
                save.assert_called_once()
            write.assert_called_once()
            self.send(scanner.Command.STOP_SCAN, 1)
        self.assertFalse(scanner.state.scanning)
        self.assertIsNone(scanner.state.transfer.scan_lock)
        scanner._end_transport.assert_called_once_with(scanner.Command.ACK_STOP, self.token)

    def test_ram_pause_between_parts_keeps_the_roll_and_frame_number(self):
        state = scanner.state
        info = MagicMock(f_frsize=1, f_bavail=230_000_000, f_blocks=256 * 1024**2)
        request = self.camera.capture_request.return_value
        self.settled_camera(request)
        state.flat_dng = b"reference"
        with patch.multiple(scanner, storage_location=1, _usb_checked=lambda: True,
                            check_available_disk_space=disk_space,
                            save_scan_dng=lambda request, name: Path(name).touch()), \
                patch.object(scanner.os, "statvfs", return_value=info), \
                patch.object(scanner.scan_transfer.Destination, "_query",
                             side_effect=lambda action, name, roll_id: json.dumps([name, "usb:1234"])) as reserve:
            self.send(scanner.Command.START_SCAN, 9)
            roll = Path(state.roll.path_pattern).parent
            state.roll.next_frame = 10000
            info.f_bavail = 90_000_000
            self.send(scanner.Command.SHOOT_RAW, 9)
            self.assertIsNotNone(state.roll.disk_wait)
            self.assertEqual(state.roll.next_frame, 10001)
            info.f_bavail = 230_000_000
            state.roll.disk_wait.next_check = 0
            self.send(scanner.Command.SHOOT_RAW, 9)  # Controller still waiting for READY.
            self.assertIsNone(state.roll.disk_wait)
            self.send(scanner.Command.SHOOT_RAW, 10)
            reserve.assert_called_once()
            self.assertEqual(scanner.scan_transfer.LAST_ROLL.read_text().strip(), "1")
            self.assertEqual(state.roll.next_frame, 10002)
            self.assertEqual((roll / "00000000.dng").read_bytes(), b"reference")
            batches = scanner.scan_transfer.batches(Path(scanner.RAW_DIRS_PATH))
            self.assertEqual([[p.name for p in paths] for *_, paths in batches],
                             [["00000000.dng", "00010000.dng"], ["00010001.dng"]])

    def test_disk_critical_and_stalled_both_abort_without_ready(self):
        scanner.state.set_raws_path = MagicMock()
        info = MagicMock(f_frsize=1, f_blocks=256 * 1024**2)
        with patch.object(scanner, "check_available_disk_space", disk_space), \
                patch.object(scanner.os, "statvfs", return_value=info), self.assertLogs(level="ERROR"):
            for free in (20_000_000, 90_000_000):
                info.f_bavail = free
                self.send(scanner.Command.START_SCAN, 1)
                if free > 30_000_000:
                    scanner.state.roll.disk_wait.started -= 61
                    scanner.state.roll.disk_wait.next_check = 0
                    self.send(scanner.Command.START_SCAN, 1)
                self.assertFalse(scanner.state.scanning)
                scanner.show_screen.assert_called_with("storage-error")
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_disk_pause_expires_even_when_polls_fail(self):
        scanner.state.set_raws_path = MagicMock()
        info = MagicMock(f_frsize=1, f_bavail=90_000_000, f_blocks=256 * 1024**2)
        with patch.object(scanner, "check_available_disk_space", disk_space), \
                patch.object(scanner.os, "statvfs", return_value=info):
            self.send(scanner.Command.START_SCAN, 1)
        scanner.state.roll.disk_wait.started -= 61
        with patch.object(scanner, "ask_arduino", return_value=None), self.assertLogs(level="ERROR"):
            scanner.loop()
        self.assertIsNone(scanner.state.transfer.scan_lock)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_unreadable_stop_status_releases_lock_before_recovery(self):
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 1)
        with patch.object(scanner, "_read_transport_status", return_value=None):
            self.send(scanner.Command.STOP_SCAN, 1)
        self.assertIsNone(scanner.state.transfer.scan_lock)
        self.assertFalse(scanner.state.scanning)
        self.assertTrue(scanner.state.needs_setup)
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)

    def test_corrupt_status_does_not_authorize_capture(self):
        data = list(struct.pack("<BBBBIHH", 142, 71, 100, 0, self.token, 1, 500))
        data.append(scanner.protocol.crc8(data))
        data[1] ^= 4
        scanner.arduino.read_i2c_block_data.return_value = data
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN, 1)
        with patch.object(scanner, "_read_transport_status", read_status), \
                patch.object(scanner, "_capture_settled"), patch.object(scanner, "save_scan_dng") as save, \
                self.assertLogs(level="ERROR"):
            self.send(scanner.Command.SHOOT_RAW, 1)
        save.assert_not_called()
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)

    def test_roll_id_alone_allows_drain_but_conflict_stops_and_blocks_start(self):
        queue = self.path.parent / "queue"
        roll = queue / "2026-12-22 at 14_32_05 @4K"
        roll.mkdir(parents=True)
        (roll / scanner.scan_transfer.MARKER).write_text("f" * 32)
        flag = queue / scanner.scan_transfer.CONFLICT
        with patch.object(scanner, "RAW_DIRS_PATH", str(queue) + "/"), \
                patch.object(scanner.state, "set_raws_path"):
            self.assertFalse(transfer_queue.has_pending_files(queue))
            scanner.manage._require_empty(queue)
            self.send(scanner.Command.START_SCAN, 1)
            self.assertTrue(scanner.state.scanning)
            frame = roll / "00000001.dng"
            frame.write_bytes(b"keep")
            flag.touch()
            scanner._check_roll_conflict()
            self.assertFalse(scanner.state.scanning)
            scanner.show_screen.assert_called_with("roll-conflict")
            self.assertTrue(transfer_queue.has_pending_files(queue))
            with self.assertRaises(ValueError):
                scanner.manage._require_empty(queue)
            self.send(scanner.Command.START_SCAN, 2)
            self.assertFalse(scanner.state.scanning)
            scanner._end_transport.assert_called_with(scanner.Command.SCAN_REJECTED, self.token)
            scanner.remove_empty_dirs()
            self.assertEqual(frame.read_bytes(), b"keep")
            flag.unlink()
            frame.unlink()
            scanner.remove_empty_dirs()
            self.assertFalse(roll.exists())

    def test_failed_reservation_blocks_first_ready(self):
        previous = self.path.parent / "2026-12-22 at 14_32_05 @2K"
        previous.mkdir()
        marker = previous / scanner.scan_transfer.MARKER
        marker.write_text("a" * 32)
        with patch.multiple(scanner, RAW_DIRS_PATH=str(self.path.parent) + "/", storage_location=1,
                            usb_volume=lambda root: "1234"), \
                patch.object(scanner.os.path, "ismount", return_value=True), \
                patch.object(scanner.scan_transfer.Destination, "_query", side_effect=OSError), \
                self.assertLogs(level="ERROR"):
            self.send(scanner.Command.START_SCAN, 1)
        self.assertIsNone(scanner.state.roll.path_pattern)
        self.assertIsNone(scanner.state.transfer.scan_lock)
        self.assertFalse(scanner.state.scanning)
        scanner.show_screen.assert_called_with("storage-error")
        scanner.arduino.write_i2c_block_data.assert_not_called()
        self.assertEqual(marker.read_text(), "a" * 32)

    def test_stop_after_last_transfer_still_syncs_then_reserves_a_new_roll(self):
        cmd = scanner.Command
        state = scanner.state
        suffixes = iter(("", " (2)"))

        def reserve(action, name, roll_id):
            self.assertEqual(action, "reserve")
            return json.dumps([name[:-4] + next(suffixes) + name[-4:], "usb:1234"])

        with patch.multiple(scanner, storage_location=1, _usb_checked=lambda: True), \
                patch.object(scanner.scan_transfer.Destination, "_query", side_effect=reserve), \
                patch.object(scanner.os, "sync") as sync:
            self.send(cmd.START_SCAN, 3)
            first = Path(state.roll.path_pattern).parent
            self.assertEqual(scanner.scan_transfer.queued_roll(first)["number"], 1)
            state.roll.next_frame = 10001
            self.send(cmd.STOP_SCAN, 3)
            scanner._poll_transfer()
            state.transfer.flush.join(timeout=2)
            self.send(cmd.START_SCAN, 4)
            self.assertFalse(state.scanning)
            scanner._poll_transfer()
            sync.assert_called_once()
            self.assertIsNone(state.transfer.scan_lock)
            self.send(cmd.START_SCAN, 5)
            self.assertTrue(state.scanning)
            second = Path(state.roll.path_pattern).parent
            self.assertNotEqual(first, second)
            self.assertEqual(scanner.scan_transfer.queued_roll(second)["number"], 2)
            self.assertEqual(state.roll.next_frame, 1)
            self.assertFalse(first.exists())

    def test_service_roll_drains_before_next_start(self):
        cmd = scanner.Command
        service = scanner.ServiceCycle()
        state = scanner.state
        frame = Path(scanner.RAW_DIRS_PATH) / "00000001.dng"
        state.roll.path_pattern = str(frame.parent / "{:08d}.dng")
        self.settled_camera(self.camera.capture_request.return_value)
        events = []
        def poll(now, command, seq, delay):
            self.sequence = seq
            self.flags = {cmd.START_SCAN: 39, cmd.SHOOT_RAW: 71, cmd.STOP_SCAN: 9}.get(command, 1)
            events.clear()
            with patch.object(scanner, "ask_arduino", side_effect=lambda:
                              events.append('panel') or [command.value, seq, 0, 0]):
                self.assertTrue(service.step(now))
            self.assertLess(events.index("panel"), events.index("remote"))
            self.assertEqual(events[-1], delay)

        state.needs_setup = True
        with patch.multiple(scanner, _poll_sleep_button=lambda now: False, _poll_target=MagicMock(),
                            _configure_controller=MagicMock(), _notify_ready=MagicMock(),
                            _is_paired=lambda: False, _check_usb_power_warning=MagicMock(),
                            _send_remote_button=lambda **kw: events.append('remote'),
                            _check_usb3_speed_warning=MagicMock(), sync_usb_resources=MagicMock(),
                            storage_location=1, _usb_checked=lambda: True,
                            save_scan_dng=lambda request, name: Path(name).touch()), \
                patch.object(transfer_queue, "_TransferSync"), patch.object(state, "set_raws_path"), \
                patch.object(scanner.time, "sleep", side_effect=events.append):
            self.assertTrue(service.step(1))
            scanner._notify_ready.assert_not_called()
            scanner._configure_controller.side_effect = lambda: setattr(state, "needs_setup", False)
            self.assertTrue(service.step(2))
            scanner._notify_ready.assert_not_called()
            poll(3, cmd.IDLE, 0, .1)
            poll(4, cmd.START_SCAN, 1, .01)
            poll(4.1, cmd.SHOOT_RAW, 1, .01)
            self.assertTrue(frame.exists())
            self.assertEqual(state.roll.next_frame, 2)
            poll(4.2, cmd.STOP_SCAN, 1, .1)
            self.assertTrue(state.transfer.draining)
            poll(5, cmd.START_SCAN, 2, .1)
            frame.unlink()
            poll(6, cmd.IDLE, 0, .1)
            self.assertIsNotNone(state.transfer.scan_lock)
            state.transfer.flush.is_alive.return_value = False
            state.transfer.flush.successful = True
            poll(7, cmd.IDLE, 0, .1)
            self.assertIsNone(state.transfer.scan_lock)
            poll(8, cmd.START_SCAN, 2, .01)
            self.assertEqual(state.roll.next_frame, 1)

    def test_service_missing_camera_sleep_wake_and_shutdown(self):
        service = scanner.ServiceCycle()
        with patch.multiple(scanner, _poll_sleep_button=MagicMock(return_value=False), idle_since=None,
                            current_screen="no-camera-connected", no_camera=True, sleep_mode=False,
                            _enter_sleep_mode=MagicMock(), _poll_target=MagicMock(), _is_paired=lambda: False,
                            _check_usb_power_warning=MagicMock(), sync_usb_resources=MagicMock(),
                            _start_shutdown_timer=MagicMock(), shutting_down=False, ask_arduino=MagicMock(return_value=None)), \
                patch.object(scanner.time, "sleep") as pause:
            self.assertTrue(service.step(2))
            self.assertEqual(scanner.idle_since, 2)
            self.assertTrue(service.step(902))
            scanner._enter_sleep_mode.assert_called_once()
            scanner.sleep_mode = True
            self.assertTrue(service.step(903))
            pause.assert_called_with(.1)
            scanner._poll_sleep_button.return_value = True
            self.assertTrue(service.step(904))
            pause.assert_called_with(.05)
            scanner.ask_arduino.assert_called_once()
            scanner._check_usb_power_warning.assert_not_called()
            scanner.shutting_down = True
            self.assertFalse(service.step(905))
            scanner._start_shutdown_timer.assert_called_once()

    def test_pending_roll_blocks_sensor_ready_start_sleep_and_switch_until_flush(self):
        cmd = scanner.Command
        state = scanner.state
        frame = Path(scanner.RAW_DIRS_PATH) / "00000001.dng"
        with patch.multiple(scanner, storage_location=0, shutter_speed=10000, sleep_mode=False,
                            show_screen=real_screen, _is_paired=lambda: True, _is_ethernet_up=lambda: True,
                            ethernet_sync_ready=True, overlay_cache={k: k for k in scanner.overlays.SCREEN_DEFINITIONS},
                            _render_scan_overlay=MagicMock(), _apply_overlay_if_ready=MagicMock(),
                            _switch_lsyncd_config=MagicMock(), set_lamp_off=MagicMock(),
                            _selected_route=lambda: 0, say_ready=MagicMock()), \
                patch.object(state, "set_raws_path"), patch.object(transfer_queue, "_TransferSync") as thread:
            self.send(cmd.START_SCAN, 1)
            self.assertTrue(state.scanning)
            frame.touch()
            self.send(cmd.STOP_SCAN, 1)
            scanner._poll_transfer()
            self.assertEqual(state.transfer.pending_count, 1)
            for event in (cmd.SHOW_INSERT_FILM, cmd.SHOW_READY_TO_SCAN):
                self.send(event)
                self.assertEqual(scanner.current_screen, "waiting-for-files-to-sync")
            for phase in ("queued", "flushing"):
                if phase == "flushing":
                    frame.unlink()
                    scanner._poll_transfer()
                    thread.return_value.is_alive.return_value = True
                    scanner._poll_transfer()
                self.send(cmd.START_SCAN, 2)
                self.assertFalse(state.scanning)
                self.assertIsNotNone(state.transfer.scan_lock)
                scanner._enter_sleep_mode()
                self.assertFalse(scanner.sleep_mode)
                scanner.switch_lsyncd_config(1)
                scanner._switch_lsyncd_config.assert_not_called()
            thread.return_value.is_alive.return_value = False
            thread.return_value.successful = True
            scanner._poll_transfer()
            self.assertFalse(state.transfer.draining)
            self.assertIsNone(state.transfer.scan_lock)
            self.assertEqual(scanner.current_screen, "ready-to-scan-net")

    def test_failed_sync_keeps_lock_until_retry_succeeds(self):
        state = scanner.state
        state.transfer.draining = True
        self.assertTrue(state.transfer.hold_scan_lock())
        with patch.object(scanner.os, "sync", side_effect=[OSError("sync failed"), None]) as sync:
            with self.assertLogs(level="ERROR"):
                scanner._poll_transfer()
                state.transfer.flush.join(timeout=2)
                scanner._poll_transfer()
            self.assertTrue(state.transfer.draining)
            self.assertIsNotNone(state.transfer.scan_lock)
            scanner.show_screen.assert_called_with("storage-error")
            scanner._poll_transfer()
            state.transfer.flush.join(timeout=2)
            scanner._poll_transfer()
            self.assertEqual(sync.call_count, 2)
            self.assertFalse(state.transfer.draining)
            self.assertIsNone(state.transfer.scan_lock)

    def test_startup_recovery_holds_original_network_target_until_sync(self):
        state = scanner.state
        frame = Path(scanner.RAW_DIRS_PATH) / "00000001.dng"
        frame.touch()
        with patch.multiple(scanner, storage_location=1, _selected_route=lambda: 1,
                            ethernet_sync_ready=False, _is_paired=lambda: True, _is_ethernet_up=lambda: True,
                            LSYNCD_ACTIVE_CONF=str(frame), LSYNCD_CONF_NET=str(frame.resolve())), \
                patch.object(scanner.subprocess, "run"):
            scanner._recover_transfer()
            self.assertTrue(state.transfer.draining)
            self.assertEqual(scanner.storage_location, 0)
            self.assertFalse(state._claim_storage(scanner.Command.SCAN_REJECTED))
            self.assertIsNotNone(state.transfer.scan_lock)
            frame.unlink()
            with patch.object(scanner.os, "sync"):
                scanner._poll_transfer()
                state.transfer.flush.join(timeout=2)
                self.assertFalse(state._claim_storage(scanner.Command.SCAN_REJECTED))
                scanner._poll_transfer()
            self.assertFalse(state.transfer.draining)
            self.assertFalse(state.transfer.recovering)
            self.assertIsNone(state.transfer.scan_lock)
            self.assertTrue(state.target_failed)
            self.assertFalse(state._claim_storage(scanner.Command.SCAN_REJECTED))

    def test_unreadable_queue_blocks_target_changes_and_keeps_lock(self):
        queue = Path(scanner.RAW_DIRS_PATH)
        queue.rmdir()
        transfer = scanner.state.transfer
        self.assertTrue(transfer.busy(queue))
        transfer.begin_recovery()
        scanner._poll_transfer()
        scanner.show_screen.assert_called_with("storage-error")
        self.assertTrue(transfer.draining)
        self.assertIsNotNone(transfer.scan_lock)
        self.assertIsNone(transfer.flush)

    def test_transfer_icon_stays_put_as_the_queue_count_appears(self):
        overlay = np.zeros((480, 640, 4), dtype=np.uint8)
        icons = []
        for usb in (False, True):
            waiting = scanner.overlays.transfer(overlay, "…", size=(640, 480), usb=usb)
            pending = scanner.overlays.transfer(overlay, "3", size=(640, 480), usb=usb)
            self.assertFalse(pending[:, :560].any())
            self.assertFalse(pending[32:].any())
            np.testing.assert_array_equal(waiting[:, :608], pending[:, :608])
            self.assertFalse(np.array_equal(waiting[:, 608:], pending[:, 608:]))
            icons.append(pending[:32, 560:608, :3])
        self.assertTrue(all(icon.any() for icon in icons))
        self.assertFalse(np.array_equal(*icons))
        self.assertFalse(overlay.any())

    def test_wide_transfer_warning_does_not_replace_other_errors_or_change_cached_slides(self):
        output = scanner.state.wide_output = MagicMock()
        scanner.state.transfer.draining = True
        scanner.state.transfer.pending_count = 12
        error = self.path.parent / "error"
        with patch.object(scanner.scan_transfer, "ERROR", error), \
                patch.multiple(scanner, menu_mode=False, overlay_cache={}, current_version_label="v1.3.0",
                               overlay_supported=True, storage_location=0, power_warning_active=False,
                               usb3_warning_active=False), \
                patch.object(scanner.overlays, "transfer_page", wraps=scanner.overlays.transfer_page) as page:
            real_screen("waiting-for-files-to-sync")
            waiting = output.show_panel.call_args.args[0]
            self.assertFalse(waiting[305:320, :, :3].any())
            error.write_text("Test roll/00003426.dng\nDetails for the log")
            real_screen("waiting-for-files-to-sync")
            stalled = output.show_panel.call_args.args[0]
            self.assertEqual(page.call_args.kwargs["filename"], "00003426.dng")
            self.assertEqual(page.call_args.kwargs["count"], 12)
            self.assertTrue(stalled[305:320, :, :3].any())
            self.assertTrue(stalled[430:, 32:230, :3].any())
            self.assertIs(scanner.display.overlay, stalled)
            np.testing.assert_array_equal(stalled[:70], waiting[:70])
            page.reset_mock()
            real_screen("transport-error")
            page.assert_not_called()
            base = scanner.overlay_cache[("transport-error", scanner.overlays.PANEL_SIZE)]
            np.testing.assert_array_equal(output.show_panel.call_args.args[0][70:], base[70:])
            error.unlink()
            real_screen("waiting-for-files-to-sync")
            np.testing.assert_array_equal(output.show_panel.call_args.args[0], waiting)
            scanner._show_preview_badge("1/125s")
            panel = output.show_panel.call_args.args[0]
            self.assertTrue(panel[390:, :80, :3].any())
            self.assertFalse(panel[:, 80:720].any())
            np.testing.assert_array_equal(scanner.display.overlay, panel)

    def test_camera_error_keeps_pending_count_visible_until_sync_finishes(self):
        state = scanner.state
        frame = Path(scanner.RAW_DIRS_PATH) / "00000001.dng"
        overlay = np.zeros((480, 640, 4), dtype=np.uint8)
        with patch.multiple(scanner, storage_location=1, show_screen=real_screen,
                            overlay_cache={name: overlay for name in scanner.overlays.SCREEN_DEFINITIONS},
                            _render_scan_overlay=MagicMock(), set_lamp_off=MagicMock()), \
                patch.object(scanner.overlays, "transfer", wraps=scanner.overlays.transfer) as badge, \
                patch.object(scanner.os, "sync"):
            frame.write_bytes(b"pending")
            state.stop_scan()
            scanner.show_screen("dng-error")
            self.assertEqual(badge.call_args.args[1], "…")
            self.assertTrue(badge.call_args.kwargs["usb"])
            scanner._poll_transfer()
            self.assertEqual(badge.call_args.args[1], "1")
            frame.unlink()
            scanner._poll_transfer()
            state.transfer.flush.join(timeout=2)
            scanner._poll_transfer()
            self.assertFalse(state.transfer.draining)
            self.assertEqual(scanner.current_screen, "dng-error")
            self.assertIs(self.camera.set_overlay.call_args.args[0], overlay)

    def test_unchecked_mount_cannot_start(self):
        with patch.multiple(scanner, storage_location=1, shutter_speed=10000, say_ready=MagicMock()), \
                patch.object(scanner.os.path, "ismount", return_value=True), \
                patch.object(scanner, "usb_volume", side_effect=OSError), self.assertLogs(level="WARNING"):
            self.send(scanner.Command.START_SCAN, 1)
            scanner.show_screen.assert_called_with("no-drive-connected")
            scanner.say_ready.assert_not_called()
            self.assertFalse(scanner.state.scanning)

    def test_switch_moved_before_start(self):
        with patch.multiple(scanner, storage_location=0, _selected_route=lambda: 1,
                            shutter_speed=10000, say_ready=MagicMock()), self.assertLogs(level="WARNING"):
            self.send(scanner.Command.START_SCAN, 1)
            self.assertFalse(scanner.state.scanning)
            scanner.say_ready.assert_not_called()

    def test_target_waits_for_scan_and_last_pending_file(self):
        with patch.multiple(scanner, storage_location=0, RAW_DIRS_PATH=str(self.path.parent),
                            _switch_lsyncd_config=MagicMock()):
            scanner.state.scanning = True
            scanner.switch_lsyncd_config(1)
            scanner.state.scanning = False
            self.path.touch()
            scanner.switch_lsyncd_config(1)
            scanner._switch_lsyncd_config.assert_not_called()
            self.assertEqual(scanner.storage_location, 0)
            self.path.unlink()
            scanner.switch_lsyncd_config(1)
            scanner._switch_lsyncd_config.assert_called_once_with(1)

    def test_gate_requires_sensor_and_stable_preview(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 400)
        self.send(cmd.LAMP_ON)
        self.send(cmd.IDLE)
        self.assertIsNone(scanner.state.flat_capture)
        self.send(cmd.SHOW_INSERT_FILM)
        for mode in (cmd.LAMP_OFF, cmd.Z3_1, cmd.Z10_1):
            self.send(mode)
            self.send(cmd.IDLE)
            self.assertIsNone(scanner.state.flat_capture)
        self.send(cmd.Z1_1)
        self.send(cmd.TOGGLE_EXPOSURE, 400)
        self.send(cmd.IDLE)
        self.assertIsNone(scanner.state.flat_capture)
        self.send(cmd.TOGGLE_EXPOSURE, 400)
        for action in (cmd.SET_EXP, cmd.IDLE, cmd.SHOW_READY_TO_SCAN):
            self.arm_gate()
            self.confirm_gate()
            self.send(action, 450, 2 if action == cmd.IDLE else 0)
            self.send(cmd.IDLE)
            self.assertIsNone(scanner.state.flat_dng)
        self.assertIsNone(scanner.state.flat_capture)
        scanner.state.set_raws_path = MagicMock()
        self.send(cmd.START_SCAN)
        self.assertEqual(scanner.state.roll.next_frame, 1)
        self.assertFalse(self.path.exists())

    def test_flat_requires_continuous_checked_empty_gate(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        read = scanner.arduino.read_i2c_block_data
        # A dropped film notification leaves the cached empty flag set.
        self.assertTrue(scanner.state.gate_empty)
        for flags, mode, damage in ((5, 0, 0), (129, 0, 0), (135, 0, 0), (133, 1, 0), (133, 0, 1)):
            data = list(struct.pack("<BBBBIHH", 142, flags, 100, mode, self.token, 1, 500))
            data.append(scanner.protocol.crc8(data) ^ damage)
            read.return_value = data
            with patch.object(scanner, "_read_transport_status", read_status), \
                    patch.object(scanner.logging, "error"):
                self.send(cmd.IDLE)
                self.assertIsNone(scanner.state.flat_capture)
            self.arm_gate()
            self.confirm_gate()
            self.assertIsNotNone(scanner.state.flat_capture.dng)
            read.reset_mock()
            with patch.object(scanner, "_read_transport_status", read_status), \
                    patch.object(scanner.logging, "error"):
                self.send(cmd.IDLE)
            read.assert_called_once()
            self.assertIsNone(scanner.state.flat_dng)
            self.assertIsNone(scanner.state.flat_capture)
            self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)

    def test_flat_waits_for_exposure_start_and_status_after_encoding(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.send(cmd.IDLE)
        capture = scanner.state.flat_capture
        self.now += 905_000_000  # Callback after warmup, first row 5 ms too early.
        self.gate_frame()
        self.assertIsNone(capture.next_shutter)
        self.gate_frame()
        self.send(cmd.IDLE)

        def finish_during_status(**kwargs):
            self.gate_frame().pack_dng.assert_called_once()
            return self.controller_status(**kwargs)

        with patch.object(scanner, "_read_transport_status", finish_during_status):
            self.send(cmd.IDLE)
        self.assertIsNone(scanner.state.flat_dng)
        self.send(cmd.IDLE)
        self.assertIsNotNone(scanner.state.flat_dng)

    def test_flat_progress_keeps_lock_and_only_confirms_a_verified_reference(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        scanner.state.locked_pot = 400
        self.send(cmd.LAMP_ON)
        original = self.camera.set_overlay.call_args.args[0]
        self.arm_gate()
        progress = self.camera.set_overlay.call_args.args[0]
        np.testing.assert_array_equal(progress[:43], original[:43])
        self.assertTrue(progress[43:71, 105:, 3].any())
        self.assertFalse(progress[71:, :, 3].any())
        self.camera.set_overlay.reset_mock()
        self.confirm_gate()
        self.camera.set_overlay.assert_not_called()
        with patch.object(scanner, "_read_transport_status", return_value=None):
            self.send(cmd.IDLE)
        np.testing.assert_array_equal(self.camera.set_overlay.call_args.args[0], original)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE)
        done = self.camera.set_overlay.call_args.args[0]
        np.testing.assert_array_equal(done[:43], original[:43])
        self.assertTrue((done[43:71, :, :3] == [118, 235, 144]).all(axis=2).any())
        self.assertFalse(done[43:, 105:, 3].any())
        with patch.object(scanner, "_configure_controller"):
            self.send(cmd.NEEDS_SETUP)
        np.testing.assert_array_equal(self.camera.set_overlay.call_args.args[0], original)

    def test_flat_holds_the_plot_but_never_reuses_a_measurement(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.arm_gate()
        self.gate_frame(level=4095)
        first = scanner.state.flat_capture.preview.image.copy()
        self.send(cmd.IDLE)
        trial = scanner.state.flat_capture
        self.assertEqual(trial.preview.shutter, 5000)
        self.gate_frame(exposure=10000).pack_dng.assert_not_called()
        h, w = first.shape[:2]
        np.testing.assert_array_equal(self.gate_display[-h-3:-3, -w-8:-8, :3], first)
        self.assertIsNone(trial.next_shutter)
        self.assertIsNone(trial.preview.image)
        self.assertIsNone(trial.dng)
        self.gate_frame()
        self.assertIsNone(trial.preview.previous_histogram)
        self.assertFalse(np.array_equal(first, trial.preview.image))
        with patch.object(scanner, "_read_transport_status", return_value=None):
            self.send(cmd.IDLE)
        self.assertIsNone(scanner.state.flat_capture)
        self.assertIsNone(scanner.state.flat_dng)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)

    def test_flat_survives_film_shutter_changes(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE)
        flat = scanner.state.flat_dng
        self.assertIsNotNone(flat)
        for pot in (420, 440):
            if pot == 440:
                self.send(cmd.SHOW_READY_TO_SCAN)
            self.send(cmd.SET_EXP, pot)
            self.send(cmd.IDLE)
            self.assertIs(scanner.state.flat_dng, flat)
            self.assertIsNone(scanner.state.flat_capture)
            self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
            overlay = self.camera.set_overlay.call_args.args[0]
            self.assertTrue(overlay[:40, :120, 3].any())
            self.assertTrue((overlay[43:71, :105, :3] == [118, 235, 144]).all(axis=2).any())
            self.assertFalse(overlay[71:, :, 3].any())

    def test_flat_preserves_film_lock_and_rechecks_after_clipping(self):
        cmd = scanner.Command
        locked = self.lock_exposure()
        saved = Path(scanner.EXPOSURE_LOCK_FILE).read_bytes()
        self.send(cmd.SHOW_INSERT_FILM)
        self.arm_gate()
        self.confirm_gate(sample=4095).pack_dng.assert_not_called()
        self.send(cmd.IDLE, 502, 1)
        self.assertEqual(self.controls["ExposureTime"], 5_000)
        self.assertEqual(scanner.shutter_speed, locked)
        self.confirm_gate().pack_dng.assert_called_once()
        self.send(cmd.IDLE, 502, 1)
        self.assertIsNotNone(scanner.state.flat_dng)
        self.assertEqual(self.controls["ExposureTime"], locked)
        self.assertEqual(scanner.state.locked_pot, 502)
        self.assertEqual(Path(scanner.EXPOSURE_LOCK_FILE).read_bytes(), saved)

    def test_flat_verifies_the_adjusted_trial_before_encoding(self):
        cmd = scanner.Command
        self.camera.camera_controls = {"ExposureTime": (60, 500000, None)}
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.arm_gate()
        self.gate_frame(level=256 + 1903, exposure=9994).pack_dng.assert_not_called()
        self.send(cmd.IDLE)
        self.assertEqual(self.controls["ExposureTime"], 18935)
        self.gate_frame(exposure=18928).pack_dng.assert_not_called()
        self.send(cmd.IDLE)
        self.gate_frame(exposure=18928).pack_dng.assert_called_once()
        self.send(cmd.IDLE)
        self.assertIsNotNone(scanner.state.flat_dng)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)

    def test_flat_timeout_and_bad_shadows_restore_film_exposure(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        for timeout in (True, False):
            self.send(cmd.LAMP_ON)
            self.arm_gate()
            if timeout:
                scanner.state.flat_capture.meter.deadline = 0
            else:
                with self.assertLogs(level="ERROR"):
                    self.confirm_gate(sample=256).pack_dng.assert_not_called()
            self.send(cmd.IDLE)
            self.send(cmd.IDLE)
            self.assertIsNone(scanner.state.flat_dng)
            self.assertIsNone(scanner.state.flat_capture)
            self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
            self.send(cmd.LAMP_OFF)

    def test_flat_encoding_failure_leaves_preview_running(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 400)
        self.send(cmd.LAMP_ON)
        self.arm_gate()
        with self.assertLogs(level="ERROR"):
            self.confirm_gate(data=b"broken")
        self.assertIsNotNone(scanner.raw_preview)
        self.send(cmd.IDLE)
        self.assertIsNone(scanner.state.flat_dng)
        self.gate_frame().pack_dng.assert_not_called()

    def test_flat_lifetime(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 500)
        self.send(cmd.LAMP_ON)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE)
        self.send(cmd.SHOW_READY_TO_SCAN)
        self.assertIsNotNone(scanner.state.flat_dng)
        self.send(cmd.SHOW_INSERT_FILM)
        self.assertIsNone(scanner.state.flat_dng)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE)
        self.camera.capture_metadata.return_value.get_result.return_value = {}
        scanner._reconfigure_camera((2028, 1520))
        self.assertIsNone(scanner.state.flat_dng)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE)
        self.send(cmd.SHOW_READY_TO_SCAN)
        self.lock_exposure()
        self.assertIsNotNone(scanner.state.flat_dng)
        self.send(cmd.SHOW_INSERT_FILM)
        self.arm_gate()
        self.confirm_gate()
        self.send(cmd.IDLE, 502, 1)
        overlay = self.camera.set_overlay.call_args.args[0]
        self.assertTrue((overlay[:40, :, :3] == [255, 206, 73]).all(axis=2).any())
        self.assertTrue((overlay[43:71, :105, :3] == [118, 235, 144]).all(axis=2).any())
        with patch.object(scanner, "sleep_mode", False), patch.object(scanner.subprocess, "run"):
            scanner._enter_sleep_mode()
            self.assertIsNone(scanner.state.flat_dng)
            self.assertFalse(scanner.state.gate_empty)

    def test_no_flat_with_sensor_disabled(self):
        cmd = scanner.Command
        self.send(cmd.LAMP_ON)
        for mode in (2, 3):
            with patch.object(scanner, "filmend_stored_idx", mode):
                self.send(cmd.SET_INITVALUES, 450)
                self.send(cmd.IDLE)
                self.assertIsNone(scanner.state.flat_capture)

    def test_flat_cannot_overwrite_an_existing_file(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 450)
        scanner.state.flat_dng = b"new"
        scanner.state.set_raws_path = MagicMock()
        self.path.write_bytes(b"existing")
        with self.assertLogs(level="ERROR"):
            self.send(cmd.START_SCAN)
        self.assertEqual(self.path.read_bytes(), b"existing")
        self.assertIsNone(scanner.state.flat_dng)
        self.assertTrue(scanner.state.scanning)
        self.assertEqual(scanner.state.roll.next_frame, 1)

    def test_failed_roll_directory_never_writes_flat_to_previous_roll(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 450)
        scanner.state.flat_dng = b"new"
        with patch.multiple(scanner, RAW_DIRS_PATH=str(self.path.parent) + "/", storage_location=1,
                            usb_volume=lambda root: "1234"), \
                patch.object(scanner.os.path, "ismount", return_value=True), \
                patch.object(scanner.scan_transfer.Destination, "_query",
                             side_effect=lambda action, name, roll_id: json.dumps([name, "usb:1234"])), \
                patch.object(Path, "mkdir", side_effect=OSError), self.assertLogs(level="ERROR"):
            self.send(cmd.START_SCAN)
        self.assertFalse(self.path.exists())
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_any_call(cmd.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def meter_frame(self, signal, *, exposure=None, gain=1):
        preview = scanner.raw_preview
        self.now += 600_000_000
        meta = {"ExposureTime": exposure or self.controls["ExposureTime"], "AnalogueGain": gain,
                "SensorTimestamp": self.now}
        request = MagicMock()
        request.config = self.config(scanner._raw_size())
        raw = np.full(scanner._raw_size()[::-1], 256, dtype="<u2")
        raw[:4:2, 801:805:2] = 256 + signal
        preview._refresh_histogram(request, raw.view("u1"), meta)

    def lock_exposure(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        self.send(cmd.LAMP_ON)
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        manual = scanner.shutter_speed
        self.meter_frame(1804)
        self.send(cmd.IDLE, 500, 1)
        self.assertAlmostEqual(self.controls["ExposureTime"], 2 * manual, delta=5)
        self.assertEqual(scanner.shutter_speed, manual)
        for exposure, gain in ((manual, 1), (None, 2)):
            self.meter_frame(3609, exposure=exposure, gain=gain)
            self.assertIsNone(scanner.raw_preview.reading)
        self.meter_frame(3609)
        self.send(cmd.IDLE, 501, 1)
        self.assertIsNone(scanner.state.locked_pot)
        self.meter_frame(3609)
        self.send(cmd.IDLE, 502, 1)
        self.assertEqual(scanner.state.locked_pot, 502)
        self.assertFalse(scanner.raw_preview.metering)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
        self.assertEqual(self.controls["AnalogueGain"], 1)
        self.assertFalse(self.controls["AeEnable"])
        return scanner.shutter_speed

    def test_lock_across_scans_and_rolls(self):
        cmd = scanner.Command
        locked = self.lock_exposure()
        scanner.state.exposure_notice_until = 1
        with patch.object(scanner, "_show_preview_badge") as badge:
            self.send(cmd.IDLE)
            badge.assert_called_once_with(scanner._format_shutter_speed(locked), locked=True, hint="")
        scanner.state.set_raws_path = MagicMock()
        self.send(cmd.START_SCAN)
        for action in (cmd.TOGGLE_EXPOSURE, cmd.SET_INITVALUES, cmd.SET_EXP, cmd.IDLE):
            for _ in range(3):
                self.send(action, 800, 1)
        self.assertEqual(self.controls["ExposureTime"], locked)
        with patch.object(scanner, "RAW_DIRS_PATH", str(self.path.parent)):
            self.send(cmd.STOP_SCAN)
        for action in (cmd.SHOW_INSERT_FILM, cmd.SHOW_READY_TO_SCAN, cmd.LAMP_ON, cmd.Z3_1, cmd.Z1_1):
            self.send(action)
        self.assertEqual(self.controls["ExposureTime"], locked)
        self.assertEqual(scanner.state.locked_pot, 502)
        self.send(cmd.TOGGLE_EXPOSURE, 505)
        self.assertIsNone(scanner.state.locked_pot)
        self.assertNotEqual(self.controls["ExposureTime"], locked)
        badge = self.camera.set_overlay.call_args.args[0]
        self.assertTrue(badge[:40, :120, 3].any())
        # The transfer icon on the right can still show gold contacts.
        self.assertFalse((badge[:40, :120, :3] == [255, 206, 73]).all(axis=2).any())

    def test_confirmed_exposure_survives_restart_until_manual_reset(self):
        cmd = scanner.Command
        locked = self.lock_exposure()
        scanner.state = scanner.State()
        scanner.shutter_speed = scanner.last_shutter_value = None
        scanner.preview_zoom = 0
        scanner.raw_preview = None
        self.controls.clear()
        self.send(cmd.SET_INITVALUES, 506)
        self.assertEqual(self.controls["ExposureTime"], locked)
        self.assertEqual(scanner.last_shutter_value, locked)
        self.assertEqual(scanner.state.locked_pot, 502)
        self.assertTrue(scanner.state.gate_empty)
        self.send(cmd.LAMP_ON)
        self.assertEqual(scanner.raw_preview.shutter, locked)
        self.send(cmd.TOGGLE_EXPOSURE, 504)
        self.assertFalse(Path(scanner.EXPOSURE_LOCK_FILE).exists())
        manual = scanner.shutter_speed
        scanner.shutter_speed = None
        self.send(cmd.SET_INITVALUES, 504)
        self.assertEqual(scanner.shutter_speed, manual)
        self.assertNotEqual(manual, locked)
        self.assertIsNone(scanner.state.locked_pot)

    def test_wake_restores_lock_before_sensor_reply_and_respects_knob_movement(self):
        cmd = scanner.Command
        locked = self.lock_exposure()
        with patch.object(scanner, "sleep_mode", False), patch.object(scanner.subprocess, "run"):
            scanner._enter_sleep_mode()
        self.complete_setup()
        self.send(cmd.SET_EXP, 530)
        self.send(cmd.SET_INITVALUES, 530)
        self.assertTrue(scanner.state.gate_empty)
        scanner.show_screen.assert_called_with("insert-film")
        for pot in (530, 501, 530, 531):
            self.send(cmd.IDLE, pot, 1)
            self.assertEqual(scanner.shutter_speed, locked)
        self.send(cmd.IDLE, 530, 1)
        self.assertIsNone(scanner.state.locked_pot)
        self.assertNotEqual(scanner.shutter_speed, locked)
        self.assertFalse(Path(scanner.EXPOSURE_LOCK_FILE).exists())

    def test_invalid_exposure_lock_uses_manual_setting(self):
        for data in (b"12500", b"299 500", b"500001 500", b"12500 -1", b"12500 1024", b"\xff"):
            with self.subTest(data=data), self.assertLogs(level="WARNING"):
                Path(scanner.EXPOSURE_LOCK_FILE).write_bytes(data)
                scanner.shutter_speed = None
                self.send(scanner.Command.SET_INITVALUES, 0)
                self.assertEqual(scanner.shutter_speed, 300)
                self.assertIsNone(scanner.state.locked_pot)

    def test_scan_badges_redraw_only_on_visible_changes(self):
        scanner.state.scanning = True
        scanner.shutter_speed = 44416
        scanner.last_shutter_value = scanner.shutter_speed
        scanner.update_fps_overlay(1.401)
        self.assertEqual(self.camera.set_overlay.call_count, 1)
        scanner.update_fps_overlay(1.449)
        self.assertEqual(self.camera.set_overlay.call_count, 1)
        scanner.update_fps_overlay(1.46)
        scanner.state.locked_pot = 0
        scanner.update_fps_overlay(1.46)
        self.assertEqual(self.camera.set_overlay.call_count, 2)
        self.assertFalse(scanner.display.overlay[:, 80:720, 3].any())
        self.assertTrue(scanner.display.overlay[:80, :80, :3].any())
        narrow = self.camera.set_overlay.call_args.args[0]
        self.assertFalse(narrow[:100, :, 3].any())
        self.assertTrue(narrow[-100:, :, 3].any())
        scanner.clear_overlay()
        scanner.update_fps_overlay(1.46)
        self.assertEqual(self.camera.set_overlay.call_count, 4)
        np.testing.assert_array_equal(narrow, self.camera.set_overlay.call_args.args[0])

    def test_padlock_clear_of_logo_and_hidden_in_manual(self):
        scanner.current_screen = "insert-film"
        scanner.last_shutter_value = scanner.shutter_speed = 300
        with patch.object(scanner, "overlay_cache", {}):
            for pot in (None, 0):
                scanner.state.locked_pot = pot
                scanner._render_scan_overlay()
                overlay = self.camera.set_overlay.call_args.args[0]
                gold = (overlay[:, :, :3] == [255, 206, 73]).all(axis=2)
                self.assertEqual(gold[430:, 60:320].any(), pot is not None)
                self.assertFalse(overlay[:426, 450:, 3].any())
        for confirm in (True, False):
            scanner._show_preview_shutter(confirm=confirm)
            overlay = self.camera.set_overlay.call_args.args[0]
            self.assertTrue((overlay[:, :, :3] == [255, 206, 73]).all(axis=2).any())

    def test_lightbulb_in_each_exposure_hint(self):
        scanner.state.locked_pot = 0
        scanner.shutter_speed = 300
        with patch.multiple(scanner, current_locale="en", _translations={}):
            for locale, _ in scanner.LOCALE_OPTIONS:
                with self.subTest(locale=locale):
                    scanner._load_locale(locale)
                    scanner._show_preview_shutter(confirm=True)
                    overlay = self.camera.set_overlay.call_args.args[0]
                    # Check the hint to the right of the gold padlock.
                    self.assertTrue((overlay[:, 120:, :3] == [255, 206, 73]).all(axis=2).any())
                    self.assertFalse(overlay[:, -1, 3].any())

    def test_auto_exposure_keeps_the_last_plot_until_each_fresh_frame(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        self.send(cmd.LAMP_ON)
        self.gate_frame(level=4095)
        plot = scanner.raw_preview.image
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        for level in (2060, 3865, 3865):
            preview = scanner.raw_preview
            self.gate_frame(gain=2)
            h, w = plot.shape[:2]
            np.testing.assert_array_equal(self.gate_display[-h-3:-3, -w-8:-8, :3], plot)
            self.assertIsNone(preview.reading)
            self.assertIsNone(preview.image)
            self.gate_frame(level=level)
            self.assertIsNone(preview.previous_histogram)
            plot = preview.image
            self.gate_frame(gain=2)
            self.assertIs(preview.image, plot)
            self.send(cmd.IDLE, 500, 1)
        self.assertEqual(scanner.state.locked_pot, 500)
        self.assertIs(scanner.raw_preview.previous_histogram, plot)
        self.assertIsNone(scanner.raw_preview.reading)
        self.gate_frame()
        self.assertIsNone(scanner.raw_preview.previous_histogram)

    def test_auto_exposure_publishes_the_reading_after_the_plot(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        self.send(cmd.LAMP_ON)
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        draw = raw_histogram.draw_histogram

        def during_draw(*args):
            self.assertIsNone(scanner.raw_preview.reading)
            return draw(*args)

        with patch.object(raw_histogram, "draw_histogram", during_draw):
            self.meter_frame(3609)
        self.assertIsNotNone(scanner.raw_preview.reading)

    def test_second_hold_cancels_pending_measurement(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        self.send(cmd.LAMP_ON)
        manual = scanner.shutter_speed
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        self.meter_frame(1804)
        plot = scanner.raw_preview.image
        self.send(cmd.IDLE, 500, 1)
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        self.assertEqual(self.controls["ExposureTime"], manual)
        self.assertIs(scanner.raw_preview.previous_histogram, plot)
        self.assertFalse(scanner.raw_preview.metering)
        self.assertIsNone(scanner.state.calibration)
        self.assertFalse(Path(scanner.EXPOSURE_LOCK_FILE).exists())

    def test_auto_exposure_ignores_stale_short_exposures_and_duplicate_frames(self):
        cmd = scanner.Command
        for mode, pot, old, measured in ((1, 21, 310, 338), (0, 18, 303, 331),
                                         (1, 5, 296, 310), (0, 62, 442, 469)):
            scanner.current_resolution_switch = mode
            self.send(cmd.SET_EXP, 6)
            self.send(cmd.LAMP_ON)
            self.send(cmd.SET_EXP, pot)
            self.send(cmd.TOGGLE_EXPOSURE, pot)
            for _ in range(2):
                self.meter_frame(3609, exposure=old)
                self.assertIsNone(scanner.raw_preview.reading)
                self.send(cmd.IDLE, pot, 1)
            self.assertIsNone(scanner._load_exposure_lock())
            self.meter_frame(3609, exposure=measured)
            self.send(cmd.IDLE, pot, 1)
            self.now -= 600_000_000  # Replay the same sensor timestamp.
            self.meter_frame(3609, exposure=measured)
            self.send(cmd.IDLE, pot, 1)
            self.assertIsNone(scanner._load_exposure_lock())
            self.meter_frame(3609, exposure=measured)
            self.send(cmd.IDLE, pot, 1)
            self.assertEqual(scanner._load_exposure_lock(), (scanner.shutter_speed, pot))
            self.send(cmd.TOGGLE_EXPOSURE, pot)

    def test_auto_exposure_locks_after_sensor_line_rounding(self):
        cmd = scanner.Command
        # E98E34 can lose another line converting the duration back to lines.
        # In 4K, halving 37914 µs requests 18957 µs but delivers 18914 µs.
        # Replay the request and measured exposure pairs from the sensor.
        for mode, minimum, pot, clipped, trial, actual in (
                (0, 114, 668, (37914,), 18928, 18914),
                (0, 114, 679, (41057, 20514), 10242, 10228),
                (1, 60, 668, (37916,), 18935, 18928),
                (1, 60, 0, (), 304, 303)):
            with self.subTest(mode=mode, pot=pot):
                scanner.current_resolution_switch = mode
                self.camera.camera_controls = {"ExposureTime": (minimum, 500000, None)}
                self.send(cmd.SET_EXP, pot)
                self.send(cmd.LAMP_ON)
                manual = scanner.shutter_speed
                self.send(cmd.TOGGLE_EXPOSURE, pot)
                for exposure in clipped:
                    self.meter_frame(3839, exposure=exposure)
                    self.send(cmd.IDLE, pot, 1)
                self.assertEqual(self.controls["ExposureTime"], trial)
                line = 15 if mode else 28
                self.meter_frame(3609, exposure=actual - line)
                self.assertIsNone(scanner.raw_preview.reading)
                self.meter_frame(3609, exposure=actual)
                self.send(cmd.IDLE, pot, 1)
                self.assertIsNone(scanner._load_exposure_lock())
                self.assertEqual(scanner.shutter_speed, manual)
                self.assertEqual(self.controls["ExposureTime"], trial)
                self.meter_frame(3609, exposure=actual)
                self.send(cmd.IDLE, pot, 1)
                self.assertEqual(scanner._load_exposure_lock(), (trial, pot))
                self.assertEqual(self.controls["ExposureTime"], trial)
                self.send(cmd.TOGGLE_EXPOSURE, pot)

    def test_clipping_on_confirmation_requires_another_measurement(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        self.send(cmd.LAMP_ON)
        manual = scanner.shutter_speed
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        for signal in (3609, 3839):
            self.meter_frame(signal)
            self.send(cmd.IDLE, 500, 1)
        self.assertIsNone(scanner.state.locked_pot)
        trial = self.controls["ExposureTime"]
        self.assertLess(trial, manual)
        self.send(cmd.SET_EXP, 550, 1)
        self.assertEqual(self.controls["ExposureTime"], trial)
        self.send(cmd.IDLE, 550, 2)
        self.assertGreater(self.controls["ExposureTime"], manual)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)

    def test_unlock_uses_three_fresh_samples_from_fixed_origin(self):
        cmd = scanner.Command
        for sign in (-1, 1):
            locked = self.lock_exposure()
            for offset in (3, 6, 9, 10, 10, 9, -10, -10, 10, 10):
                self.send(cmd.SET_EXP, 502 + sign * offset)
            self.send(cmd.IDLE)  # No new reading.
            self.assertEqual(scanner.shutter_speed, locked)
            self.send(cmd.IDLE, 502 + sign * 10, 1)
            self.assertIsNone(scanner.state.locked_pot)
            self.assertNotEqual(scanner.shutter_speed, locked)

    def test_calibration_failure_and_interruption_restore_manual(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 500)
        manual = scanner.shutter_speed
        self.send(cmd.TOGGLE_EXPOSURE, 500)
        self.assertIsNone(scanner.state.calibration)
        self.send(cmd.LAMP_ON)
        for interruption in ("timeout", "motion", "dark", "scan"):
            self.send(cmd.TOGGLE_EXPOSURE, 500)
            self.meter_frame(3839)
            plot = scanner.raw_preview.image
            self.send(cmd.IDLE, 500, 1)
            self.assertLess(self.controls["ExposureTime"], manual)
            if interruption == "scan":
                scanner.state.set_raws_path = MagicMock()
                self.send(cmd.START_SCAN)
                self.send(cmd.SET_EXP, 800)
            elif interruption == "motion":
                self.send(cmd.IDLE, 500, 2)
            else:
                if interruption == "dark":
                    self.meter_frame(0)
                    plot = scanner.raw_preview.image
                else:
                    scanner.state.calibration.deadline = 0
                with self.assertLogs(level="WARNING"):
                    self.send(cmd.IDLE, 500, 1)
            if interruption != "scan":
                self.assertIs(scanner.raw_preview.previous_histogram, plot)
            self.assertEqual(self.controls["ExposureTime"], manual)
            self.assertIsNone(scanner.state.calibration)
            self.assertIsNone(scanner.state.locked_pot)

    def test_preview_and_focus(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 0)
        self.send(cmd.LAMP_ON)
        self.assertEqual(self.controls["ExposureTime"], 300)
        self.assertFalse(self.controls["AeEnable"])
        self.assertIsNotNone(scanner.raw_preview)
        self.send(cmd.SET_EXP, 1023)
        slow = self.controls["ExposureTime"]
        self.assertGreater(slow, 490000)
        self.assertGreater(self.controls["FrameDurationLimits"][1], slow)
        for zoom in (cmd.Z3_1, cmd.Z10_1):
            self.send(zoom)
            self.send(cmd.SET_EXP, 400)
            self.assertTrue(self.controls["AeEnable"])
            self.assertEqual(self.controls["AeMeteringMode"], scanner.controls.AeMeteringModeEnum.Spot)
            self.assertEqual(self.controls["ExposureValue"], -1.0)
            self.assertEqual(self.controls["ExposureTime"], 0)
            self.assertEqual(self.controls["AnalogueGain"], 0)
            self.assertIsNone(scanner.raw_preview)
        self.send(cmd.Z1_1)
        self.assertFalse(self.controls["AeEnable"])
        self.assertEqual(self.controls["ExposureValue"], 0.0)
        self.assertEqual(self.controls["AeMeteringMode"], scanner.controls.AeMeteringModeEnum.CentreWeighted)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
        self.assertLess(self.controls["ExposureTime"], slow)
        self.assertEqual(self.controls["AnalogueGain"], 1)
        self.assertEqual(self.controls["ScalerCrop"], (0, 0, 4056, 3040))
        self.send(cmd.LAMP_OFF)
        self.assertIsNone(scanner.raw_preview)

    def test_zoom_badge_only_in_focus_views(self):
        self.send(scanner.Command.SET_EXP, 600)
        badges = []
        for zoom in (3, 6):
            scanner._show_preview(zoom)
            overlay = self.camera.set_overlay.call_args.args[0]
            self.assertEqual(overlay.shape, (480, 640, 4))
            self.assertTrue(overlay[:48, :120, 3].any())
            self.assertFalse(overlay[48:, :, 3].any())
            self.assertFalse(overlay[:, 120:, 3].any())
            badges.append(overlay)
        self.assertFalse(np.array_equal(*badges))
        scanner._show_preview(1)
        first = self.camera.set_overlay.call_args.args[0]
        self.assertTrue(first[:40, :120, 3].any())
        self.send(scanner.Command.SET_EXP, 400)
        second = self.camera.set_overlay.call_args.args[0]
        self.assertTrue(second[:40, :120, 3].any())
        self.assertFalse(np.array_equal(first, second))

    def test_histogram_tracks_frames_while_turning_exposure_knob(self):
        cmd = scanner.Command
        self.send(cmd.SET_EXP, 600)
        self.send(cmd.LAMP_ON)
        request = MagicMock()
        request.config = {"raw": {"size": (32, 24), "format": "SGRBG12"}}
        raw = np.full((24, 32), 4095, dtype="<u2")

        def frame(exposure):
            preview = scanner.raw_preview
            meta = {"ExposureTime": exposure, "AnalogueGain": 1.0}
            preview._refresh_histogram(request, raw.view("u1"), meta)
            self.assertIsNotNone(preview.image)
            return preview.image

        with patch.object(raw_histogram, "time") as clock:
            clock.monotonic.return_value = 1.0
            initial = scanner.shutter_speed
            bright = frame(initial)
            self.send(cmd.SET_EXP, 500)
            intermediate = scanner.shutter_speed
            self.assertIs(frame(initial), bright)
            self.send(cmd.SET_EXP, 400)
            # The camera is still one setting behind the knob.
            raw.fill(2048)
            middle = frame(intermediate)
            self.assertLess(middle.shape[1], bright.shape[1])
            raw.fill(512)
            final = frame(scanner.shutter_speed)
            self.assertFalse(np.array_equal(final, middle))
            self.assertIs(frame(scanner.shutter_speed), final)
            clock.monotonic.return_value = 1.4
            self.assertIsNot(frame(scanner.shutter_speed), final)

        self.send(cmd.Z3_1)
        self.send(cmd.Z1_1)
        self.assertIsNone(scanner.raw_preview.image)

    def test_late_initial_exposure(self):
        self.send(scanner.Command.LAMP_ON)
        scanner.tell_arduino.assert_called_with(scanner.Command.TELL_INITVALUES)
        self.assertIsNone(scanner.raw_preview)
        self.send(scanner.Command.SET_INITVALUES, 320)
        self.assertFalse(self.controls["AeEnable"])
        self.assertIsNotNone(scanner.raw_preview)
        scanner.show_screen.assert_not_called()
        shutter = scanner.shutter_speed
        with self.assertLogs(level="WARNING"):
            self.send(scanner.Command.SET_EXP, 1024)
        self.assertEqual(scanner.shutter_speed, shutter)

    def test_focus_stays_centred_on_original_crop(self):
        self.send(scanner.Command.SET_EXP, 450)
        for base in ((0, 0, 4056, 3040), (12, 24, 4032, 3000),
                     (2, 0, 4052, 3040), (2, 0, 4053, 3040)):
            scanner.default_scaler_crop = base
            left, top, width, height = base
            for zoom in (3, 6, 3, 1):
                with self.subTest(base=base, zoom=zoom):
                    scanner._show_preview(zoom)
                    x, y, w, h = self.controls["ScalerCrop"]
                    if zoom == 1:
                        self.assertEqual((x, y, w, h), base)
                    else:
                        self.assertAlmostEqual(w, width / zoom, delta=2)
                        self.assertAlmostEqual(h, height / zoom, delta=2)
                        self.assertTrue(all(v % 2 == 0 for v in (x, y, w, h)))
                    self.assertAlmostEqual(x + w / 2, left + width / 2, delta=0.5)
                    self.assertAlmostEqual(y + h / 2, top + height / 2, delta=0.5)

    def test_start_rechecks_resolution_before_claiming_roll_and_discards_old_flat(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 450)
        self.camera.capture_metadata.return_value.get_result.return_value = {}
        for selected, size, suffix in ((0, scanner.FULL_RESOLUTION, " @4K"),
                                        (1, scanner.HALF_RESOLUTION, " @2K")):
            scanner.state.flat_dng = b"previous resolution"
            scanner.state.roll.exposure = 1234
            self.gpio.input.side_effect = [selected, selected]
            at_reservation = []

            def reserve():
                at_reservation.append((scanner._resolution_suffix(), scanner.state.flat_dng,
                                       scanner.state.roll.exposure))

            with patch.object(scanner.state, "set_raws_path", reserve):
                self.send(cmd.START_SCAN, 1)
            self.assertTrue(scanner.state.scanning)
            self.assertEqual(at_reservation, [(suffix, None, None)])
            config = self.camera.configure.call_args.args[0]
            self.assertEqual(config["sensor"], {"output_size": size, "bit_depth": 12})
            self.assertEqual(config["raw"]["size"], size)
            self.send(cmd.STOP_SCAN, 1)

    def test_start_retries_a_failed_resolution_change_without_another_toggle(self):
        self.send(scanner.Command.SET_INITVALUES, 450)
        self.gpio.input.side_effect = lambda pin: 0 if pin == 17 else 1
        self.camera.capture_metadata.return_value.get_result.return_value = {}
        configure = self.camera.configure.side_effect
        self.camera.configure.side_effect = RuntimeError("sensor busy")
        with self.assertLogs(level="ERROR"):
            self.send(scanner.Command.START_SCAN, 1)
        self.assertFalse(scanner.state.scanning)
        self.camera.configure.side_effect = configure
        with patch.object(scanner.state, "set_raws_path"):
            self.send(scanner.Command.START_SCAN, 1)
        self.assertTrue(scanner.state.scanning)
        self.assertTrue(scanner.camera_running)
        self.assertEqual(self.camera.configure.call_count, 2)

    def test_unstable_switch_or_wrong_sensor_mode_rejects_start(self):
        scanner.state.set_raws_path = MagicMock()
        self.gpio.input.side_effect = [1, 0, 1, 1]
        with self.assertLogs(level="WARNING"):
            self.send(scanner.Command.START_SCAN, 1)
        self.camera.camera_configuration.return_value = self.config(scanner.FULL_RESOLUTION)
        with self.assertLogs(level="ERROR"):
            self.send(scanner.Command.START_SCAN, 1)
        scanner.state.set_raws_path.assert_not_called()
        self.assertEqual(scanner._end_transport.call_args_list,
                         [call(scanner.Command.SCAN_REJECTED, self.token)] * 2)
        self.assertFalse(scanner.state.scanning)
        scanner.arduino.write_i2c_block_data.assert_not_called()

    def test_pending_shot_without_start_cannot_adopt_a_roll(self):
        scanner.shutter_speed = 10000
        scanner.state.set_raws_path = MagicMock()
        with self.assertLogs(level="ERROR"):
            self.send(scanner.Command.SHOOT_RAW, 4)
        self.camera.configure.assert_not_called()
        scanner.state.set_raws_path.assert_not_called()
        self.camera.capture_request.assert_not_called()
        scanner._end_transport.assert_called_once_with(scanner.Command.ABORT_SCAN, self.token)
        self.assertFalse(scanner.state.scanning)

    def test_dng_rejects_wrong_sensor_stream_or_encoded_geometry(self):
        request = MagicMock()
        for stream, key, value in (("sensor", "output_size", scanner.FULL_RESOLUTION),
                                   ("sensor", "bit_depth", 10), ("raw", "format", "SRGGB12"),
                                   ("raw", "format", "SGRBG12_CSI2P"), ("raw", "stride", 4052),
                                   ("raw", "stride", 4058), ("raw", "framesize", 4096),
                                   ("raw", "size", scanner.FULL_RESOLUTION)):
            with self.subTest(key=key, value=value):
                request.config = self.config()
                request.config[stream][key] = value
                with self.assertRaises(ValueError):
                    scanner.save_scan_dng(request, self.path)
        request.pack_dng.assert_not_called()
        scanner.current_resolution_switch = 0
        request.config = self.config(scanner.FULL_RESOLUTION)
        request.pack_dng.return_value = fixture(model="RaspberryPi imx477")[0]
        with self.assertRaisesRegex(ValueError, "DNG"):
            scanner.save_scan_dng(request, self.path)
        self.assertFalse(self.path.exists())

    def test_resolution_switch(self):
        self.send(scanner.Command.SET_EXP, 450)
        self.send(scanner.Command.LAMP_ON)
        self.camera.capture_metadata.return_value.get_result.return_value = {}
        for zoom in (1, 3, 6):
            scanner._show_preview(zoom)
            badge = self.camera.set_overlay.call_args.args[0]
            self.camera.set_overlay.reset_mock()
            self.controls.clear()
            scanner._reconfigure_camera((2028, 1520))
            if zoom > 1:
                np.testing.assert_array_equal(self.camera.set_overlay.call_args.args[0], badge)
            self.assertEqual(self.controls["AeEnable"], zoom > 1)
            metering = scanner.controls.AeMeteringModeEnum
            self.assertEqual(self.controls["AeMeteringMode"], metering.Spot if zoom > 1 else metering.CentreWeighted)
            self.assertEqual(self.controls["ExposureValue"], -1.0 if zoom > 1 else 0.0)
            self.assertEqual(self.controls["Saturation"], 0.0 if zoom > 1 else 1.0)
            x, y, w, h = self.controls["ScalerCrop"]
            self.assertAlmostEqual(w, 4056 / zoom, delta=2)
            self.assertAlmostEqual(h, 3040 / zoom, delta=2)
            self.assertAlmostEqual(x + w / 2, 2028, delta=0.5)
            self.assertAlmostEqual(y + h / 2, 1520, delta=0.5)
            self.assertEqual(scanner.raw_preview is None, zoom > 1)

    def test_scan_from_focus(self):
        scanner.awb_stored_idx = scanner.AWB_OFF
        self.send(scanner.Command.Z3_1)
        self.assertFalse(self.controls["AwbEnable"])
        self.assertEqual(self.controls["Saturation"], 0.0)
        self.assertEqual(self.controls["ColourGains"], (1.0, 1.0))
        self.send(scanner.Command.SET_EXP, 600)
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN)
        self.assertIsNotNone(scanner.raw_preview)
        self.camera.set_overlay.assert_called_with(None)
        self.assertEqual(self.controls["Saturation"], 1.0)
        self.assertFalse(self.controls["AeEnable"])
        self.assertEqual(self.controls["ExposureValue"], 0.0)
        self.assertEqual(self.controls["AeMeteringMode"], scanner.controls.AeMeteringModeEnum.CentreWeighted)
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
        self.assertEqual(self.controls["AnalogueGain"], 1)
        self.assertTrue(self.controls["AwbEnable"])
        self.assertEqual(self.controls["ColourGains"], (0.0, 0.0))
        self.assertEqual(self.controls["ScalerCrop"], (0, 0, 4056, 3040))

    def test_preview_wb_menu(self):
        cmd = scanner.Command
        path = Path(scanner.AWB_FILE)
        self.assertEqual(scanner._load_awb_setting(), scanner.AWB_ON)
        path.write_bytes(b"1")  # Older firmware's fluorescent preset.
        with patch.object(scanner, "_eeprom_backup_all") as backup, \
                patch.object(scanner, "_show_settings_page"), patch.object(scanner, "show_ready_to_scan"):
            self.send(cmd.AWB_ENTER)
            self.send(cmd.AWB_NEXT)
            self.send(cmd.AWB_CANCEL)
            self.send(cmd.AWB_ENTER)
            self.send(cmd.AWB_CONFIRM)
            backup.assert_not_called()
            self.assertEqual(path.read_bytes(), b"1")
            for value, action, saved in ((scanner.AWB_OFF, cmd.AWB_NEXT, b"3"),
                                         (scanner.AWB_ON, cmd.AWB_PREV, b"2")):
                self.send(cmd.AWB_ENTER)
                self.send(action)
                self.send(cmd.AWB_CONFIRM)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(scanner.awb_stored_idx, value)
                self.assertEqual(scanner._load_awb_setting(), value)
                scanner.tell_arduino.assert_called_with(cmd.AWB_EXIT)
            self.assertEqual(backup.call_count, 2)
            self.camera.set_controls.assert_not_called()

    def test_preview_wb_eeprom_round_trip(self):
        self.assertEqual(scanner.settings_backup.files[5], str(ROOT / "raspi/.awb_mode"))
        for value in (b"0", b"1", b"2", b"3"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                files = {i: Path(root) / str(i) for i in (4, 5, 6)}
                data = b"\x04\x00\x02ab\x05\x00\x01" + value + b"\x06\x00\x011"
                image = bytes([0xc7, len(data), 0]) + data
                backup = scanner.SettingsBackup(42, files)
                with patch.multiple(scanner, settings_backup=backup, AWB_FILE=files[5]), \
                        patch.object(backup, "_read_bytes", side_effect=[image[:3], data, b"\0" + image[1:], image]), \
                        patch.object(backup, "_write_bytes") as write:
                    scanner._eeprom_backup_all()
                    write.assert_not_called()
                    expected = scanner.AWB_OFF if value == b"3" else scanner.AWB_ON
                    self.assertEqual(scanner._load_awb_setting(), expected)
                    scanner._eeprom_backup_all()
                    self.assertEqual(write.call_args_list, [
                        call(scanner.arduino, 0, b"\x00"), call(scanner.arduino, 1, image[1:]),
                        call(scanner.arduino, 0, image[:1]),
                    ])

    def test_preview_wb_only_changes_display(self):
        self.send(scanner.Command.SET_EXP, 600)
        request = MagicMock()
        request.config = self.config()
        request.get_metadata.return_value = {"ExposureTime": scanner.shutter_speed,
                                             "AnalogueGain": 1.0, "ColourGains": (2.0, 4.0)}
        raw = np.tile(np.array([[2176, 1216], [736, 2176]], dtype="<u2"), (760, 1014))
        raw.flags.writeable = False
        main = np.zeros((480, 640, 4), dtype="u1")
        original, _ = fixture(model="RaspberryPi imx477")
        request.pack_dng.return_value = original

        results = []
        with patch.object(scanner, "MappedArray", mapped_arrays(raw, main), create=True):
            for mode, expected in ((scanner.AWB_ON, [188, 188, 188]), (scanner.AWB_OFF, [137, 188, 99])):
                scanner.awb_stored_idx = mode
                scanner.state.scanning = False
                scanner.state.transfer.release_scan_lock()
                scanner._apply_camera_controls()
                for zoom in (3, 6):
                    scanner._show_preview(zoom)
                    self.assertEqual(self.controls["AwbEnable"], mode == scanner.AWB_ON)
                    self.assertTrue(self.controls["AeEnable"])
                    self.assertEqual(self.controls["Saturation"], 0.0)
                scanner._show_preview(1)
                self.assertEqual(self.controls["Saturation"], 1.0)
                scanner._preview_frame(request)
                np.testing.assert_array_equal(main[0, 0, :3], expected)
                meter = scanner.raw_preview.image.copy()
                scanner.state.set_raws_path = MagicMock()
                self.send(scanner.Command.START_SCAN)
                main.fill(0)
                scanner._preview_frame(request)
                np.testing.assert_array_equal(main[0, 0, :3], expected)
                path = self.path.with_name(f"{mode}.dng")
                scanner.save_scan_dng(request, path)
                results.append((meter, self.controls.copy(), path.read_bytes()))
        np.testing.assert_array_equal(results[0][0], results[1][0])
        self.assertEqual(results[0][1:], results[1][1:])

    def test_status_and_menu_share_the_wide_panel_even_after_hdmi_fallback(self):
        output = scanner.state.wide_output = MagicMock()
        with patch.multiple(scanner, overlay_cache={}, menu_mode=False, pairing_mode=False,
                            wifi_mode=False, remote_panel=None, overlay_supported=True,
                            last_shutter_value=8000, power_warning_active=False, usb3_warning_active=False):
            real_screen("ready-to-scan")
            panel = output.show_panel.call_args.args[0]
            self.assertEqual(panel.shape, (480, 800, 4))
            self.assertTrue(panel[478, 445, :3].any())
            self.assertIs(scanner.display.overlay, panel)
            self.assertFalse(scanner.display.overlay[478, 365, :3].any())
            scanner.state.notice_text = "Firmware v1.4 available"
            scanner._render_scan_overlay()
            self.assertTrue(output.show_panel.call_args.args[0][293:325, :, :3].any())
            self.assertFalse(panel[293:325, :, :3].any())
            scanner.menu_mode = True
            scanner._show_settings_page("menu", ["Scan destination", "Language"], 1)
            self.assertIs(scanner.display.overlay, output.show_panel.call_args.args[0])
            self.assertTrue((output.show_panel.call_args.args[0][125, 32, :3] == [213, 27, 42]).all())
            self.camera.set_overlay.assert_not_called()
            output.show_panel.side_effect = RuntimeError("HDMI overlay commit failed")
            with self.assertLogs(level="ERROR"):
                scanner._show_settings_page("menu", ["Scan destination", "Language"], 0)
            self.assertIsNone(scanner.state.wide_output)
            self.assertEqual(self.camera.set_overlay.call_args.args[0].shape, (480, 640, 4))
            self.assertEqual(scanner.display.overlay.shape, (480, 800, 4))
            self.assertTrue((scanner.display.overlay[100, 32, :3] == [213, 27, 42]).all())

    def test_private_wide_retry_and_fallback_stay_local(self):
        output = scanner.state.wide_output = MagicMock()
        output.show_panel.side_effect = [RuntimeError("Overlays not supported"), None,
                                         RuntimeError("HDMI overlay commit failed")]
        with patch.multiple(scanner, overlay_cache={}, menu_mode=True, pairing_mode=False,
                            wifi_mode=True, overlay_supported=True, overlay_retry_count=0):
            scanner._show_private_page(scanner.wifi_setup_overlay, "Filmkorn 4F3A", "RW9KCTP73BFX", scanner._)
            self.assertIsNotNone(scanner.state.overlay_retry)
            with patch.object(scanner.time, "monotonic", return_value=float("inf")):
                scanner._poll_overlay()
            self.assertIsNone(scanner.state.overlay_retry)
            self.assertEqual(output.show_panel.call_args.args[0].shape, (480, 800, 4))
            self.camera.set_overlay.assert_not_called()
            with self.assertLogs(level="ERROR"):
                scanner._show_access_screen(["Wi-Fi", "Name"])
            self.assertEqual(self.camera.set_overlay.call_args.args[0].shape, (480, 640, 4))
            self.assertEqual(scanner.display.mode, scanner.monitor.WIFI_SCREEN)
            self.assertIsNone(scanner.display.overlay)
            self.assertIsNone(scanner.display.frame)
            self.assertIsNone(scanner.pending_overlay)
            self.assertIsNone(scanner.state.preview_panel)
            self.assertEqual(scanner.overlay_cache, {})

    def test_preview_shares_the_wide_panel_and_keeps_the_camera_image_clean(self):
        output = scanner.state.wide_output = MagicMock()
        self.send(scanner.Command.SET_EXP, 600)
        self.send(scanner.Command.LAMP_ON)
        self.gate_frame(level=2060)
        scanner._poll_overlay()
        pixels = output.show_panel.call_args.args[0]
        self.assertEqual(pixels.shape, (480, 800, 4))
        self.assertTrue(pixels[:, :80, :3].any())
        self.assertFalse(pixels[:, 80:720].any())
        self.assertTrue(pixels[:, 720:, :3].any())
        mirror = scanner.display.overlay
        np.testing.assert_array_equal(mirror, pixels)
        self.assertTrue((self.gate_display[-80:, :, :3] == self.gate_display[0, 0, :3]).all())
        output.show_panel.reset_mock()
        scanner._poll_overlay()
        self.gate_frame(level=2060)
        scanner._poll_overlay()
        output.show_panel.assert_not_called()
        self.assertIs(scanner.display.overlay, mirror)
        self.assertIsNone(scanner.display.frame)
        scanner.display.snapshot({})
        self.gate_frame(level=4095)
        scanner._poll_overlay()
        np.testing.assert_array_equal(scanner.display.frame, self.gate_display)
        self.assertFalse(np.shares_memory(scanner.display.frame, self.gate_display))
        self.assertFalse(np.shares_memory(mirror, pixels))
        self.assertFalse(np.array_equal(mirror[:, 720:], scanner.display.overlay[:, 720:]))
        np.testing.assert_array_equal(scanner.display.overlay, output.show_panel.call_args.args[0])
        scanner._show_preview(3)
        self.assertFalse(output.show_panel.call_args.args[0][:, 720:, :3].any())
        self.assertFalse(scanner.display.overlay[:, 80:720].any())
        np.testing.assert_array_equal(scanner.display.overlay, output.show_panel.call_args.args[0])
        scanner._show_preview(1)
        self.gate_frame()
        scanner._set_private_overlay(np.full((480, 640, 4), 17, dtype="u1"))
        output.show_panel.reset_mock()
        scanner._poll_overlay()
        output.show_panel.assert_not_called()
        self.assertIsNone(scanner.display.overlay)
        self.assertIsNone(scanner.display.frame)

    def test_wide_preview_falls_back_if_the_plane_rejects_the_buffer(self):
        output = scanner.state.wide_output = MagicMock()
        self.send(scanner.Command.SET_EXP, 600)
        self.send(scanner.Command.LAMP_ON)
        self.gate_frame()
        output.show_panel.side_effect = RuntimeError("HDMI overlay commit failed")
        with self.assertLogs(level="ERROR"):
            scanner._poll_overlay()
        self.assertIsNone(scanner.state.wide_output)
        self.assertIs(self.camera.set_overlay.call_args.args[0], scanner.state.preview_fallback)
        scanner.display.snapshot({})
        self.gate_frame(level=4095)
        scanner._poll_overlay()
        self.assertTrue((self.gate_display[-60:, :, :3] != self.gate_display[0, 0, :3]).any())
        self.assertTrue((scanner.display.frame[-60:, :, :3] == self.gate_display[0, 0, :3]).all())
        self.assertFalse(scanner.display.overlay[:, 80:720].any())
        self.assertTrue(scanner.display.overlay[144:163, 720:, :3].any())

    def test_wide_scan_keeps_progress_outside_the_frame_and_stops_metering(self):
        output = scanner.state.wide_output = MagicMock()
        self.send(scanner.Command.SET_EXP, 600)
        self.send(scanner.Command.LAMP_ON)
        self.gate_frame()
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN)
        self.assertTrue(scanner.state.scanning)
        first = output.show_panel.call_args.args[0]
        self.assertFalse(first[:, :720, :3].any())
        self.assertTrue(first[:48, 720:, :3].any())
        self.assertFalse(first[48:, 720:, :3].any())
        output.show_panel.reset_mock()
        with patch.object(scanner.os, "listdir") as listing:
            scanner.update_fps_overlay(2.1)
            scanner.update_fps_overlay(2.1)
            listing.assert_not_called()
        output.show_panel.assert_called_once()
        pixels = output.show_panel.call_args.args[0]
        self.assertFalse(pixels[:, 80:720].any())
        self.assertTrue(pixels[:80, :80, :3].any())
        self.assertFalse(pixels[80:, :, :3].any())
        mirror = scanner.display.overlay
        np.testing.assert_array_equal(mirror, pixels)
        output.show_panel.reset_mock()
        with patch.object(raw_histogram, "measure") as measure:
            self.gate_frame()
            scanner._poll_overlay()
            measure.assert_not_called()
        output.show_panel.assert_not_called()
        for name in ("00000001.dng", "00000002.dng", "00000003.dng.tmp", scanner.scan_transfer.MARKER):
            (self.path.parent / name).touch()
        with patch.object(scanner.state.transfer, "poll") as drain:
            scanner._poll_transfer()
            scanner._poll_transfer()
            drain.assert_not_called()
        self.assertEqual(scanner.state.preview_panel.pending, 2)
        output.show_panel.assert_called_once()
        self.assertFalse(mirror[48:80, 720:, :3].any())
        np.testing.assert_array_equal(scanner.display.overlay, output.show_panel.call_args.args[0])
        self.assertTrue(output.show_panel.call_args.args[0][48:80, 720:, :3].any())
        self.assertFalse(scanner.state.transfer.draining)
        self.assertEqual(scanner.state.transfer.pending_count, 0)
        with patch.object(scanner, "overlay_cache", {}):
            real_screen("waiting-for-files-to-sync")
            self.assertTrue((output.show_panel.call_args.args[0][:, :, 3] == 255).all())
            self.assertIsNone(scanner.state.preview_panel)
            scanner.clear_overlay()
            resumed = output.show_panel.call_args.args[0]
            self.assertFalse(resumed[:, 80:720].any())
            self.assertTrue(resumed[:80, :80, :3].any())
            scanner.update_fps_overlay(2.1)
            scanner._poll_transfer()
        with patch.object(scanner.os, "listdir", side_effect=OSError):
            scanner._poll_transfer()
        self.assertIsNone(scanner.state.preview_panel.pending)
        self.assertFalse(output.show_panel.call_args.args[0][48:80, 720:, :3].any())
        output.show_panel.side_effect = RuntimeError("HDMI overlay commit failed")
        with self.assertLogs(level="ERROR"):
            scanner._poll_transfer()
        self.assertIs(self.camera.set_overlay.call_args.args[0], scanner.state.preview_fallback)
        self.assertTrue(scanner.display.overlay[48:80, 720:, :3].any())
        self.assertIsNone(scanner.state.wide_output)
        with patch.object(scanner.os, "listdir") as listing:
            scanner._poll_transfer()
            listing.assert_not_called()
        scanner.display.snapshot({})
        previous = scanner.display.overlay
        with patch.object(scanner.os, "listdir", return_value=["00000001.dng"]):
            scanner._poll_transfer()
            self.assertEqual(scanner.state.preview_panel.pending, 1)
            self.assertFalse(np.array_equal(previous, scanner.display.overlay))
            scanner._poll_transfer()
            self.assertFalse(scanner.display.overlay[:, 80:720].any())

    def test_scan_keeps_preview_colours_without_metering(self):
        self.send(scanner.Command.SET_EXP, 600)
        self.send(scanner.Command.LAMP_ON)
        request = MagicMock()
        request.config = {"raw": {"size": (16, 16), "format": "SGRBG12"},
                          "main": {"size": (640, 480)}}
        request.get_metadata.return_value = {"ExposureTime": scanner.shutter_speed, "AnalogueGain": 1.0}
        raw = np.tile(np.array([[256, 4095], [256, 4095]], dtype="<u2"), (8, 8))
        main = np.zeros((480, 648, 4), dtype="u1")

        with patch.object(scanner, "MappedArray", mapped_arrays(raw, main), create=True):
            scanner.display.snapshot({})
            scanner._preview_frame(request)
            self.assertIsNotNone(scanner.raw_preview.image)
            expected = main[0, 0, :3].copy()
            np.testing.assert_array_equal(expected, [255, 188, 0])
            self.assertEqual(scanner.display.frame.shape, (480, 640, 4))
            self.assertTrue(scanner.display.frame.flags.c_contiguous)
            self.assertTrue((scanner.display.frame[422:, :, :3] == expected).all())
            self.assertTrue((main[120:360, 160:480, :3] == expected).all())
            for row in (119, 360):
                self.assertTrue((main[row, 160:480, :3] == [255, 204, 63]).all())
            self.assertTrue((main[422:, 420:640, :3] != expected).any())
            scanner.state.set_raws_path = MagicMock()
            self.send(scanner.Command.START_SCAN)
            main[:, :640, :3] = [255, 0, 255]
            with patch.object(raw_histogram, "measure") as measure:
                scanner._preview_frame(request)
                measure.assert_not_called()
            self.assertTrue((main[:, :640, :3] == expected).all())
            self.assertFalse(main[:, 640:].any())
            self.assertFalse(main[:, :, 3].any())

    def test_dng_publication(self):
        # Fail at the last operation before the frame becomes visible to lsyncd.
        def interrupt(source, dest, **kwargs):
            self.assertFalse(self.path.exists())
            self.assertEqual(Path(source).read_bytes(), b"complete")
            raise OSError("publication interrupted")

        with patch.object(scanner.os, "link", side_effect=interrupt), self.assertRaises(OSError):
            scanner.scan_dng.write(self.path, b"complete")
        self.assertEqual(list(self.path.parent.iterdir()), [])
        scanner.scan_dng.write(self.path, b"retry")
        with self.assertRaises(FileExistsError):
            scanner.scan_dng.write(self.path, b"duplicate")
        self.assertEqual(self.path.read_bytes(), b"retry")

    def test_motor_result_requires_checksum_and_readback(self):
        cmd = scanner.Command.MOTOR_CALIB_RESULT.value
        def reply(value):
            data = [cmd, value, value ^ 255]
            return data + [scanner.protocol.crc8(data), cmd ^ 255]

        damaged = reply(255)
        damaged[1] ^= 128
        bad_crc = reply(127)
        bad_crc[3] ^= 1
        status = scanner.TransportStatus(1, 127, 0, self.token, 0, 0)
        for data, reported in [(damaged, status), (bad_crc, status), (reply(127), None), (reply(255), status),
                               (reply(129), status), (reply(127), status._replace(flags=0)),
                               ([cmd, 127, 0, 0, cmd ^ 255], status), (reply(127), status)]:
            with self.subTest(data=data, status=reported), patch.multiple(
                    scanner, create=True, arduino_i2c_address=42, MOTOR_CALIB_FILE=str(self.path),
                    _read_transport_status=MagicMock(return_value=reported),
                    _eeprom_backup_all=MagicMock(), show_ready_to_scan=MagicMock()):
                self.path.write_text("174")
                scanner.state.needs_setup = False
                scanner.arduino.read_i2c_block_data.return_value = data
                scanner.show_screen.reset_mock()
                scanner.loop()
                if data == reply(127) and reported == status:
                    self.assertEqual(scanner._load_motor_calib(), 127)
                    scanner._eeprom_backup_all.assert_called_once()
                else:
                    self.assertEqual(scanner._load_motor_calib(), 174)
                    scanner._eeprom_backup_all.assert_not_called()
                    self.assertEqual(scanner.state.needs_setup, data != reply(255))
                    scanner.show_screen.assert_called_once_with("motor-calibration-failed")

    def test_start_after_lost_menu_exit(self):
        menus = [(flag, True) for flag in ("menu_mode", "update_mode", "pairing_mode", "target_mode",
                                           "wifi_mode", "unpair_mode", "logs_mode")]
        menus.extend(("active_setting", scanner.SettingSelection(page, 0, [], ""))
                     for page in ("awb", "locale", "filmend"))
        for flag, value in menus:
            with self.subTest(flag=flag, value=value), patch.multiple(
                    scanner, **{flag: value}, show_ready_to_scan=MagicMock(), pairing_session=None):
                scanner._end_transport.reset_mock()
                self.send(scanner.Command.START_SCAN, 2)
                scanner._end_transport.assert_called_once_with(scanner.Command.SCAN_REJECTED, self.token)
                self.assertFalse(getattr(scanner, flag))
                self.assertIsNone(scanner.pairing_session)
                self.assertFalse(scanner.state.scanning)
                scanner.arduino.write_i2c_block_data.assert_not_called()
                scanner.show_ready_to_scan.assert_called_once()

    def test_start_does_not_bypass_required_target_selection(self):
        with patch.multiple(scanner, menu_mode=True, target_mode=True, target_validation_error=True):
            self.send(scanner.Command.START_SCAN, 2)
            scanner._end_transport.assert_called_once_with(scanner.Command.SCAN_REJECTED, self.token)
            scanner.tell_arduino.assert_called_once_with(scanner.Command.TARGET_REENTER)
            self.assertTrue(scanner.target_mode)
            self.assertFalse(scanner.state.scanning)

    def test_stop_supersedes_start_in_menu(self):
        stopped = scanner.TransportStatus(9, 100, 0, self.token, 2, 0)
        with patch.multiple(scanner, menu_mode=True, _read_transport_status=lambda: stopped):
            self.send(scanner.Command.START_SCAN, 2)
            scanner._end_transport.assert_not_called()
            self.send(scanner.Command.STOP_SCAN, 2)
            scanner._end_transport.assert_called_once_with(scanner.Command.ACK_STOP, self.token)

    def test_dng(self):
        original, offsets = fixture(model="RaspberryPi imx477")
        request = MagicMock()
        request.config = self.config()
        request.pack_dng.return_value = original
        scanner.save_scan_dng(request, self.path)
        expected = bytearray(original)
        matrix = (3240970, -1537383, -498611, -969244, 1875968, 41555, 55630, -203977, 1056972)
        for i, value in enumerate(matrix):
            struct.pack_into("<ii", expected, offsets[50721] + 8*i, value, 1000000)
        struct.pack_into("<6I", expected, offsets[50728], *([1] * 6))
        expected[offsets[50936]:offsets[50936]+26] = b"Filmkorn Technical RGB v1\0"
        self.assertEqual(self.path.read_bytes(), expected)
        with self.assertRaises(FileExistsError):
            scanner.save_scan_dng(request, self.path)

    def test_bad_frame_stops_transport(self):
        self.send(scanner.Command.SET_EXP, 500)
        scanner.state.scanning = scanner.state.roll.warmup_needed = True
        scanner.state.roll.sequence = 1
        request = self.camera.capture_request.return_value
        self.settled_camera(request)
        request.pack_dng.return_value = b"broken"
        with self.assertLogs(level="ERROR"), patch.object(scanner, "RAW_DIRS_PATH", str(self.path.parent)):
            self.send(scanner.Command.SHOOT_RAW, 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(scanner.state.roll.next_frame, 0)
        self.assertFalse(scanner.state.scanning)
        scanner._end_transport.assert_any_call(scanner.Command.ABORT_SCAN, self.token)
        scanner.arduino.write_i2c_block_data.assert_not_called()
        scanner.show_screen.assert_called_with("dng-error")


class Histogram(unittest.TestCase):
    def test_queue_rejects_previous_line_and_accepts_all_quantized_knob_settings(self):
        # Default IMX477 line lengths in pixel clocks at 840 MHz.
        for size, clocks in ((scanner.HALF_RESOLUTION, 11856), (scanner.FULL_RESOLUTION, 23213)):
            for pot in range(1025):
                requested = int(300 * np.exp(pot * scanner.EXPOSURE_VAL_FACTOR)) if pot < 1024 else 500000
                lines = requested * 840 // clocks
                actual = lines * clocks // 840
                meta = dict(AnalogueGain=1, SensorTimestamp=1_000_000_000, ExposureTime=actual)
                self.assertEqual(raw_histogram.settled_exposure(meta, size, requested, 0), actual)
                meta["ExposureTime"] = (lines - 1) * clocks // 840
                self.assertIsNone(raw_histogram.settled_exposure(meta, size, requested, 0, queued=True))

    def test_transient_clipping_is_rechecked_before_accepting_a_dim_result(self):
        for size in (scanner.HALF_RESOLUTION, scanner.FULL_RESOLUTION):
            meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, size)
            trial = 9998
            history = []
            for index in range(8):
                peak = round(3609 * trial / 50000)
                history.append((trial, peak))
                trial = meter.next_shutter(trial, trial, peak, index == 0)
                if trial is None:
                    break
            self.assertIsNone(trial)
            self.assertEqual([u for u, _ in history[:3]], [9998, 4999, 9998])
            self.assertEqual(history[-1], history[-2])
            self.assertAlmostEqual(history[-1][1] / 3839, .94, delta=.002)
            meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, size)
            self.assertEqual(meter.next_shutter(10000, 10000, 722, True), 5000)
            self.assertEqual(meter.next_shutter(5000, 5000, 361, False), 10000)
            with self.assertRaisesRegex(ValueError, "Repeated clipping"):
                meter.next_shutter(10000, 10000, 722, True)

    def test_auto_exposure_can_reach_an_adjacent_line_at_short_exposures(self):
        for size, minimum, requested, measured, peak, expected, final_peak in (
                (scanner.HALF_RESOLUTION, 60, 310, 303, 2036, 546, 3669),
                (scanner.FULL_RESOLUTION, 114, 614, 600, 3093, 714, 3680)):
            with self.subTest(size=size):
                meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, size, minimum)
                trial = meter.next_shutter(requested, measured, peak, False)
                self.assertIn(trial, range(expected, expected + raw_histogram.LINE_US[size] + 1))
                self.assertEqual(meter.next_shutter(trial, expected, final_peak, False), trial)
                self.assertIsNone(meter.next_shutter(trial, expected, final_peak, False))

    def test_meter_can_lock_between_a_dim_trial_and_a_clipped_highlight(self):
        # A single site clips at 6028 µs and the 94% backoff is too dim.
        # Even a request of 6028 µs can still land one line below clipping.
        for clipped, half, dim, trial, actual, peak in (
                (3748.5, 1843, 3525.25, 5791, 5771, 3590),
                (3608.75, 1796, 3386.5, 6028, 6000, 3592)):
            with self.subTest(trial=trial):
                meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, scanner.FULL_RESOLUTION, 114)
                self.assertEqual(meter.next_shutter(6050, 6028, clipped, True), 3014)
                self.assertEqual(meter.next_shutter(3014, 3000, half, False), 5666)
                self.assertEqual(meter.next_shutter(5666, 5657, dim, False), trial)
                self.assertEqual(meter.next_shutter(trial, actual, peak, False), trial)
                self.assertIsNone(meter.next_shutter(trial, actual, 3600, False))

    def test_rounded_ceiling_cannot_keep_retrying_a_clipped_line(self):
        meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, scanner.FULL_RESOLUTION, 114)
        self.assertEqual(meter.next_shutter(386, 371, 3839, True), 300)
        self.assertEqual(meter.next_shutter(300, 285, 2998.5, False), 386)
        with self.assertRaisesRegex(ValueError, "Repeated clipping"):
            meter.next_shutter(386, 371, 3839, True)

    def test_verify_measured_shutter_and_signal_across_sensor_lines(self):
        for size, line in ((scanner.HALF_RESOLUTION, 14.1143), (scanner.FULL_RESOLUTION, 27.6345)):
            meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, size)
            for actual in (9997, 9998):
                self.assertEqual(meter.next_shutter(10000, actual, 3609, False), 10000)
            self.assertIsNone(meter.next_shutter(10000, 9998, 3609, False))
            for start, target in ((300, 339), (300, 495000), (500000, 340), (500000, 500000)):
                meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, size)
                trial = start
                for _ in range(20):
                    actual = int((trial // line) * line)
                    peak = round(3609 * actual / target)
                    trial = meter.next_shutter(trial, actual, min(3839, peak), peak >= 3839)
                    if trial is None:
                        break
                self.assertIsNone(trial)
                self.assertLessEqual(abs(actual - target), max(line / 2 + 1, .02 * target))

    def test_exposure_limits_reject_unusable_frames(self):
        meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, scanner.HALF_RESOLUTION)
        self.assertEqual(meter.next_shutter(496000, 496000, 500, False), 500000)
        with self.assertRaises(ValueError):
            meter.next_shutter(500000, 500000, 500, False)
        with self.assertRaises(ValueError):
            meter.next_shutter(300, 290, 3839, True)

    def test_film_contents_counts_cells_across_the_ffc_area_only(self):
        config = {"size": (32, 264), "format": "SGRBG12"}
        raw = np.full((264, 40), 4095, dtype="<u2")  # Bright margins and row padding.
        gate = raw[:, 6:30]
        for y, x in ((0, 0), (0, 1), (1, 0), (1, 1)):
            gate[:] = 4094
            gate[y:198:2, x::2] = 4095  # Exactly 75%, one clipped site per cell.
            self.assertFalse(raw_histogram.gate_clipped(raw.view("u1"), config))
            gate[262+y, 22+x] = 4095
            self.assertTrue(raw_histogram.gate_clipped(raw.view("u1"), config))
        gate[:198] = 4095
        gate[198:] = 4094
        self.assertFalse(raw_histogram.gate_clipped(raw.view("u1"), config))

    def test_exposure_peak_checks_full_height_and_each_bayer_phase(self):
        config = {"size": (32, 260), "format": "SGRBG12"}
        raw = np.full((260, 40), 4095, dtype="<u2")
        film = raw[:, 6:30]
        for y in (0, 1, 126, 127, 256, 257):
            for x in (0, 1, 20, 21):
                film[:] = 256
                film[y:y+4:2, x:x+4:2] = 3256
                self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config), (3000, False))
        film[0, 0] = 4095
        self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config), (3000, False))
        self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config, flat=True), (3000, True))

    def test_isolated_faults_cannot_set_the_peak_or_block_a_lock(self):
        config = {"size": (32, 260), "format": "SGRBG12"}
        raw = np.full((260, 40), 4095, dtype="<u2")
        film = raw[:, 6:30]
        film[:] = 256
        film[50, 8] = 4094
        film[127, 9] = film[129, 18] = 4095
        self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config), (0, False))
        film[:4:2, :4:2] = 3865
        for value in (0, 4094, 4095):
            film[0, 0] = value
            reading = raw_histogram.exposure_peak(raw.view("u1"), config)
            self.assertEqual(reading, (3609, False))
            meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, scanner.FULL_RESOLUTION)
            self.assertEqual(meter.next_shutter(5824, 5800, *reading), 5824)
            self.assertIsNone(meter.next_shutter(5824, 5800, *reading))
        film[-1, -1] = 4096
        with self.assertRaisesRegex(ValueError, "12 bits"):
            raw_histogram.exposure_peak(raw.view("u1"), config)

    def test_nearby_clipped_sites_still_trigger_backoff_across_strips_and_at_edges(self):
        config = {"size": (32, 260), "format": "SGRBG12"}
        raw = np.full((260, 40), 4095, dtype="<u2")
        film = raw[:, 6:30]
        for y, x in ((0, 0), (127, 10), (128, 18), (257, 21)):
            for dy, dx in ((1, 0), (0, 1), (2, 0), (0, 2), (1, 1), (2, 2), (2, -2)):
                film[:] = 3865
                film[y, x + max(0, -dx)] = film[y + dy, x + max(0, dx)] = 4095
                reading = raw_histogram.exposure_peak(raw.view("u1"), config)
                self.assertTrue(reading[1])
                meter = raw_histogram.ExposureCalibration(scanner.SHUTTER_SPEED_RANGE, scanner.FULL_RESOLUTION)
                self.assertEqual(meter.next_shutter(5824, 5800, *reading), 2900)

    def test_calibration_sees_sky_outside_the_live_histogram(self):
        for width, height, left, right in ((4056, 3040, 730, 3854), (2028, 1520, 366, 1926)):
            with self.subTest(width=width):
                config = {"size": (width, height), "format": "SGRBG12"}
                self.assertEqual(raw_histogram.calibration_bounds(width, height),
                                 (left, 0, right, height))
                raw = np.full((height, width + 8), 4095, dtype="<u2")
                raw[:, left:right] = 512
                before = raw_histogram.measure(raw.view("u1"), config)
                raw[:4, left:left+4] = 3856
                self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config), (3600, False))
                raw[-1, right-1] = 4095
                self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config), (3600, False))
                self.assertEqual(raw_histogram.exposure_peak(raw.view("u1"), config, flat=True), (3600, True))
                after = raw_histogram.measure(raw.view("u1"), config)
                for a, b in zip(before, after):
                    np.testing.assert_array_equal(a, b)

    def test_outline_follows_sampled_bayer_cells(self):
        for width, height in ((4056, 3040), (2028, 1520)):
            with self.subTest(width=width):
                rgb = np.full((480, 640, 3), 127, dtype="u1")
                raw_histogram._draw_meter_outline(rgb, width, height)
                left, top, right, bottom = raw_histogram.inset_bounds(width, height)
                rows, _ = raw_histogram._sample_rows(width, height, width // 2, 640, 480)
                y, x = np.divmod(rows, width // 2)
                inside = (2*x >= left) & (2*x < right) & (y >= top) & (y < bottom)
                self.assertTrue((rgb[inside] == 127).all())
                # The faint inner stroke borders the metered cells on all four sides.
                for axis in (0, 1):
                    for step in (-1, 1):
                        edge = np.roll(inside, step, axis) & ~inside
                        self.assertTrue((rgb[edge] == 159).all())
                        self.assertTrue((rgb[np.roll(edge, step, axis)] == 96).all())

    def test_warning_sides_and_exposure_direction(self):
        counts = np.zeros((3, 128))
        counts[:, [8, -1]] = 1  # Both bins also contain unclipped values.
        clear = [0, 0, 0]
        base = raw_histogram.draw_histogram(counts, clear, clear)
        self.assertEqual(base.shape[1], 170)
        for low, high in ((clear, clear), ([1, 0, 2], clear), (clear, [0, 2, 1]),
                          ([1, 0, 0], [0, 1, 0]), ([1, 1, 1], [1, 1, 1])):
            with self.subTest(low=low, high=high):
                panel = raw_histogram.draw_histogram(counts, low, high)
                np.testing.assert_array_equal(panel[:, -170:-18], base[:, :-18])
                margin = panel[:, :-170]
                if any(low) != any(high):
                    arrow = margin[:, :32]
                    # The arrowhead points down on the side the knob turns toward.
                    self.assertEqual(bool((arrow[26, 1] == 255).all()), any(low))
                    self.assertEqual(bool((arrow[26, 30] == 255).all()), any(high))
                    self.assertFalse((arrow[:15] == 255).any())
                    self.assertFalse((arrow[39:] == 255).any())
                    margin = margin[:, 32:]
                self.assertEqual(margin.shape[1], 18 if any(low) else 0)
                for side, clips in ((margin, low), (panel[:, -18:], high)):
                    for row, count in zip(np.split(side, 3), clips):
                        self.assertEqual(bool((row != 12).any()), bool(count))

    def test_black_level_and_unsampled_sites(self):
        config = {"size": (16, 16), "format": "SGRBG12"}
        raw = np.zeros((16, 20), dtype="<u2")
        left, top, right, bottom = raw_histogram.inset_bounds(*config["size"])
        film = raw[top:bottom, left:right]
        film[:] = 257
        counts, low, high = raw_histogram.measure(raw.view("u1"), config)
        self.assertEqual(low, [0, 0, 0])
        self.assertEqual(high, [0, 0, 0])
        film[2:4, 2:4] = [[256, 255], [0, 256]]
        film[4, 3] = 4095
        raw.flags.writeable = False
        after, low, high = raw_histogram.measure(raw.view("u1"), config)
        np.testing.assert_array_equal(after, counts)
        self.assertEqual(low, [1, 2, 1])
        self.assertEqual(high, [1, 0, 0])

    def test_inset_edges_and_bayer_order(self):
        for width, height, dx, dy in ((4056, 3040, 1020, 764), (2028, 1520, 510, 382)):
            left, top, right, bottom = raw_histogram.inset_bounds(width, height)
            self.assertEqual((left, top, width - right, height - bottom), (dx, dy, dx, dy))
            self.assertEqual(3 * (right - left), 4 * (bottom - top))
            raw = np.full((height, width + 8), 4095, dtype="<u2")
            film = raw[dy:height-dy, dx:width-dx]
            film[:] = 320
            # A fully clipped gate outside the rectangle must leave the meter clear.
            counts, shadows, clipped = raw_histogram.measure(
                raw.view("u1"), {"size": (width, height), "format": "SGRBG12"})
            self.assertEqual(shadows, [0, 0, 0])
            self.assertEqual(clipped, [0, 0, 0])
            self.assertEqual(counts[:, -1].sum(), 0)
            film[0, 0] = film[-1, -1] = 4095
            film[0, -1] = 4095
            film[-1, 0] = 256
            for fmt in ("SGRBG12", "SRGGB12", "SBGGR12", "SGBRG12"):
                with self.subTest(width=width, fmt=fmt):
                    config = {"size": (width, height), "format": fmt}
                    counts, shadows, clipped = raw_histogram.measure(raw.view("u1"), config)
                    self.assertEqual(shadows, [int(c == fmt[3]) for c in "RGB"])
                    sites = fmt[1] + fmt[2] + fmt[4]
                    self.assertEqual(clipped, [sites.count(c) for c in "RGB"])
                    samples = film[::8, ::8].size
                    np.testing.assert_array_equal(counts.sum(axis=1), [samples] * 3)
                    self.assertEqual(counts[:, -1].sum(), 0.5 if fmt[1] == "G" else 1)

    def test_counts_include_unsampled_sites_and_ignore_padding(self):
        raw = np.full((16, 20), 4095, dtype="<u2")
        raw[:, :16] = 4094
        raw[6:8, 6:8] = 4095
        raw[4, 5] = 4095
        raw[4, 3] = 4095  # Just outside the inset.
        config = {"size": (16, 16), "format": "SGRBG12"}
        counts, shadows, clipped = raw_histogram.measure(raw.view("u1"), config)
        self.assertEqual(shadows, [0, 0, 0])
        self.assertEqual(clipped, [2, 2, 1])
        np.testing.assert_array_equal(counts[:, -1], [1, 1, 1])
        self.assertEqual(counts.sum(), 3)

    def test_preview_samples_whole_cells_and_skips_padding(self):
        for fmt in ("SGRBG12", "SRGGB12", "SBGGR12", "SGBRG12"):
            for stride in (8, 12):
                with self.subTest(fmt=fmt, stride=stride):
                    raw = np.full((8, stride), 65535, dtype="<u2")
                    for i, colour in enumerate(fmt[1:5]):
                        y, x = divmod(i, 2)
                        raw[y::2, x:8:2] = {"R": 4095, "G": 256, "B": 256}[colour]
                    raw[2:4, 6:8] = 4095
                    raw[6:8, 2:4] = 256
                    raw.flags.writeable = False
                    rgb = np.zeros((2, 2, 3), dtype="u1")
                    config = {"size": (8, 8), "format": fmt}
                    raw_histogram._draw_rgb(raw.view("u1"), config, rgb)
                    np.testing.assert_array_equal(rgb, [
                        [[255, 0, 0], [255, 255, 255]],
                        [[0, 0, 0], [255, 0, 0]],
                    ])

    def test_preview_leaves_raw_untouched(self):
        request = MagicMock()
        request.config = {"raw": {"size": (16, 16), "format": "SGRBG12"}, "main": {"size": (640, 480)}}
        request.get_metadata.return_value = {"ExposureTime": 12500, "AnalogueGain": 1.0}
        raw = np.full((16, 32), 15, dtype="u1")
        main = np.zeros((480, 640, 4), dtype="u1")

        raw_histogram.RawPreview(12500).draw(request, mapped_arrays(raw, main), show_histogram=True)
        self.assertTrue(main[:, :, :3].any())
        self.assertFalse(main[:, :, 3].any())
        self.assertTrue((raw == 15).all())

    def test_wait_for_manual_exposure(self):
        request = MagicMock()
        panel = raw_histogram.RawPreview(12500)
        for shutter, gain in ((1000, 1), (12500, 4)):
            request.get_metadata.return_value = {"ExposureTime": shutter, "AnalogueGain": gain}
            panel._refresh_histogram(request, None, request.get_metadata())
            self.assertIsNone(panel.image)
