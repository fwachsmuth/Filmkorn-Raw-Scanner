"""Scanner scheduling and roll boundaries with simulated hardware."""

import unittest
from unittest.mock import MagicMock, call, patch

import test_capture
from test_capture import scanner as pi


class ServiceCycle(unittest.TestCase):
    def test_controller_ack_precedes_remote_and_periodic_work_keeps_its_cadence(self):
        events = MagicMock()
        events.button.return_value = False
        events.stopped.return_value = True
        events.switch.return_value = 1
        service = pi.ServiceCycle()

        def step(now, expected, running=True):
            events.reset_mock()
            self.assertEqual(service.step(now), running)
            self.assertEqual(events.mock_calls, expected)

        with patch.multiple(pi, create=True, state=pi.State(), current_screen="insert-film",
                            idle_since=None, sleep_mode=False, shutting_down=False, no_camera=False,
                            update_mode=False, update_dialog=pi.UpdateDialog(), update_process=None,
                            storage_location=1, _is_paired=lambda: True, _poll_sleep_button=events.button,
                            _check_roll_conflict=events.conflict, _poll_transfer=events.transfer,
                            _poll_target=events.target, sync_usb_resources=events.resources,
                            _poll_overlay=events.overlay, _poll_controller=events.controller,
                            _transport_stopped=events.stopped,
                            _ack_panel=events.ack, _poll_update=events.update,
                            _send_remote_button=events.remote, _check_usb_power_warning=events.power,
                            _check_usb3_speed_warning=events.speed, _select_resolution=events.resolution,
                            GPIO=MagicMock(input=events.switch), _start_shutdown_timer=events.shutdown), \
                patch.object(pi.time, "sleep", events.pause):
            panel = [call.overlay(), call.controller(), call.ack()]
            checks = [call.remote(), call.power(), call.speed()]
            resolution = [call.switch(17), call.resolution(1)]
            step(.49, [call.button(.49), *panel, call.stopped(), *checks, call.pause(.1)])
            step(.5, [call.button(.5), *panel, *checks, *resolution, call.pause(.1)])
            pi.update_mode = True
            step(1, [call.button(1), call.conflict(), call.transfer(), call.target(1),
                     *panel, call.update(), *checks, call.pause(.02)])
            pi.update_mode = False
            pi.state.scanning = True
            step(2, [call.conflict(), call.transfer(), call.target(2), *panel,
                     call.remote(), call.power(), call.pause(.01)])
            pi.state.scanning = False
            step(2.1, [call.button(2.1), call.resources(True), *panel, *checks, *resolution, call.pause(.1)])
            pi.shutting_down = True
            step(5, [*panel, *checks, *resolution, call.shutdown()], running=False)

    def test_new_roll_restarts_warmup_and_fps_but_keeps_film_lock(self):
        capture = test_capture.Capture()
        self.addCleanup(capture.doCleanups)
        capture.setUp()
        capture.settled_camera(capture.camera.capture_request.return_value)
        state = pi.state
        state.locked_pot = 502
        cmd = pi.Command
        with patch.multiple(pi, shutter_speed=10000, save_scan_dng=MagicMock(),
                            update_fps_overlay=MagicMock()), \
                patch.object(state, "set_raws_path"), patch.object(pi.time, "sleep"), \
                patch.object(pi.time, "time", return_value=10) as clock:
            capture.send(cmd.START_SCAN, 1)
            capture.send(cmd.SHOOT_RAW, 1)
            clock.return_value = 10.25
            capture.send(cmd.SHOOT_RAW, 2)
            pi.update_fps_overlay.assert_called_once_with(4)
            self.assertEqual(state.roll.exposure, 10000)
            self.assertFalse(state.roll.warmup_needed)
            capture.send(cmd.STOP_SCAN, 3)

            capture.token = 0x78563412
            capture.send(cmd.START_SCAN, 0x102)
            pi.arduino.write_i2c_block_data.assert_called_with(
                42, 141, [0x12, 0x34, 0x56, 0x78, 2, 1, 0x4c])
            self.assertEqual((state.locked_pot, pi.shutter_speed), (502, 10000))
            self.assertEqual(state.roll.next_frame, 1)
            self.assertTrue(state.roll.warmup_needed)
            self.assertIsNone(state.roll.exposure)
            clock.return_value = 20
            capture.send(cmd.SHOOT_RAW, 0x102)
            pi.update_fps_overlay.assert_called_once_with(4)
            clock.return_value = 20.5
            capture.send(cmd.SHOOT_RAW, 0x103)
            self.assertEqual(pi.update_fps_overlay.call_args_list, [call(4), call(2)])
