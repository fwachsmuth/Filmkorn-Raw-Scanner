"""Exercise background release checks and the manual menu without a network or scanner."""

from collections import deque
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from test_capture import scanner as pi

notices = pi.update_notice
release = notices.Notice("v1.4.0", "b" * 40, "- Faster Wi-Fi\n- Film detection\n- Auto exposure")
installed = pi.releases.Release("v1.3.0", "a" * 40)


class Notifications(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / "settings/update-notice.json"
        stack.enter_context(patch.object(notices, "CACHE", self.cache))
        self.state = pi.State()
        self.state.startup_confirmed = True
        self.state.notices.load(installed.tag)
        stack.enter_context(patch.multiple(
            pi, create=True, state=self.state, _translations={}, current_locale="en",
            current_screen="insert-film", idle_since=1, preview_zoom=0, arduino=MagicMock(),
            shutting_down=False, sleep_mode=False, no_camera=False, update_in_progress=False,
            menu_mode=False, update_mode=False, update_dialog=pi.UpdateDialog(), update_process=None,
            power_warning_active=False, usb3_warning_active=False, _render_scan_overlay=MagicMock(),
            _show_settings_page=MagicMock(), menu_selected=0, MENU_ITEMS=pi.MENU_GROUPS[pi.Page.MAIN]))
        pi._load_locale("en")
        self.read = pi.arduino.read_i2c_block_data
        report = [pi.Command.STEP_TIMING.value] + [0] * 9
        self.read.return_value = [*report, pi.protocol.crc8(report)]
        self.now = stack.enter_context(patch.object(pi.time, "time", return_value=1800000000))

    def result(self, notice=release):
        self.state.notices.mailbox = deque([notice])
        pi._poll_update_notice()

    def reload(self, label=installed.tag):
        self.state.notices = notices.UpdateNotices()
        self.state.notices.load(label)
        self.state.notice_text = ""
        return self.state.notices

    def test_worker_returns_during_capture_and_waits_for_idle_before_publishing(self):
        started, finish = threading.Event(), threading.Event()

        def slow_check(root, current, previous):
            started.set()
            finish.wait(3)
            return release

        with patch.object(notices, "latest", side_effect=slow_check) as check, \
                patch.object(threading.Thread, "start", autospec=True, side_effect=threading.Thread.start) as start:
            pi._poll_update_notice()
            self.assertTrue(started.wait(2))
            pi._poll_update_notice()
            self.assertFalse(self.state.notice_text)
            self.state.scanning = True
            finish.set()
            start.call_args.args[0].join(3)
            pi._poll_update_notice()
            self.state.scanning = False
            self.state.transfer.draining = True
            pi._poll_update_notice()
            self.state.transfer.draining = False
            self.assertFalse(self.cache.exists())
            pi._render_scan_overlay.assert_not_called()
            self.read.assert_called_once()
            pi._poll_update_notice()
            check.assert_called_once_with(pi.repo_root, (1, 3, 0), None)
            pi._render_scan_overlay.assert_called_once()
            self.assertEqual(self.state.notice_text, "Firmware v1.4.0 available")
            self.assertEqual(pi.idle_since, 1)
            self.assertTrue(self.cache.is_file())

    def test_only_checks_on_an_idle_status_screen_with_stopped_motor(self):
        with patch.object(notices.threading, "Thread") as thread:
            for owner, attr, value in (
                    (pi, "preview_zoom", 1), (pi, "menu_mode", True), (pi, "sleep_mode", True),
                    (pi, "current_screen", "storage-error"), (pi, "power_warning_active", True),
                    (pi, "shutting_down", True), (self.state, "startup_confirmed", False),
                    (self.state.transfer, "pending_count", 1), (self.state, "scanning", True)):
                with self.subTest(attr=attr), patch.object(owner, attr, value):
                    pi._poll_update_notice()
            self.read.assert_not_called()
            self.read.return_value[-1] ^= 1
            pi._poll_update_notice()
            self.state.notice_retry = 0
            self.read.side_effect = OSError()
            pi._poll_update_notice()
            thread.assert_not_called()
            self.assertFalse(self.cache.exists())

    def test_daily_check_survives_restart_offline_failure_and_withdrawal(self):
        self.result()
        pending = self.reload()
        self.assertTrue(pending.unread)
        self.assertFalse(pending.due(self.now.return_value + notices.DAY - 1))
        self.now.return_value += notices.DAY
        self.assertTrue(pending.due(self.now.return_value))
        with patch.object(notices, "remote_refs", side_effect=TimeoutError), \
                patch.object(threading, "Thread") as thread:
            pi._poll_update_notice()
            thread.call_args.kwargs["target"]()
            pi._poll_update_notice()
        self.assertEqual(pending.current, release)
        self.assertFalse(pending.due(self.now.return_value))
        self.assertTrue(pending.due(self.now.return_value + 900))
        self.result(None)
        self.assertFalse(self.state.notice_text)
        self.assertIsNone(self.reload().current)

    def test_dismissal_is_per_version_and_does_not_remove_menu_notes(self):
        self.result()
        with patch.object(pi.releases, "list_tags", return_value=(installed,)), \
                patch.object(pi.releases, "current_tag", return_value=installed.tag), \
                patch.object(threading, "Thread"), patch.object(pi, "_start_update") as launch:
            pi._enter_update_mode()
            self.assertFalse(self.state.notice_text)
            self.assertFalse(self.reload().unread)
            self.assertEqual(self.state.notices.current, release)
            newer = pi.releases.Release("v1.5.0", "c" * 40)
            pi.update_dialog.mailbox.append((installed, release.release, newer))
            pi._poll_update()
            self.assertEqual(pi.update_dialog.selected, 1)
            highlights = pi._show_settings_page.call_args.kwargs["highlights"]
            self.assertEqual(highlights, (1, "What's new in v1.4.0", release.notes))
            pi._move_update_selection(1)
            self.assertEqual(pi._show_settings_page.call_args.kwargs["note"], "Current: v1.3.0")
            pi._move_update_selection(-1)
            pi._update_confirm()
            self.assertEqual(pi.update_dialog.confirmation, 0)
            self.assertIn("b" * 12, pi._show_settings_page.call_args.kwargs["note"])
            launch.assert_not_called()
        pi.update_mode = False
        self.result(notices.Notice("v1.5.0", newer.revision, "Next"))
        self.assertTrue(self.state.notices.unread)
        self.assertIsNone(self.reload("v1.5.0").current)

    def test_menu_notes_and_localized_values_follow_the_selected_row(self):
        self.result()
        with patch.multiple(pi, _load_awb_setting=lambda: 0, _load_target_setting=lambda: 0,
                            _backup_incomplete=False):
            pi._show_menu_screen()
            self.assertEqual(pi._show_settings_page.call_args.kwargs["values"][4], "v1.4.0 available")
            pi._load_locale("de")
            self.state.menu_group = pi.Page.MAINTENANCE
            pi.MENU_ITEMS = pi.MENU_GROUPS[pi.Page.MAINTENANCE]
            pi._show_menu_screen()
            self.assertEqual(pi._show_settings_page.call_args.kwargs["values"][0], "v1.4.0 verfügbar")
            highlights = pi._show_settings_page.call_args.kwargs["highlights"]
            self.assertEqual(highlights, (0, "Neu in v1.4.0", ("Faster Wi-Fi", "Film detection", "Auto exposure")))
            pi.menu_selected = 1
            pi._show_menu_screen()
            self.assertEqual(pi._show_settings_page.call_args.kwargs["note"], pi._("maintenance.logs"))
            self.assertTrue(self.state.notices.unread)

    def test_revisions_and_operator_choices_take_precedence_over_the_notice(self):
        self.result()
        dialog = pi.update_dialog = pi.UpdateDialog(preferred=release.release)
        older = pi.releases.Release("v1.2.0", "0" * 40)
        dialog.set_tags((older, installed))
        dialog.move(-1)
        dialog.set_tags((older, installed, release.release))
        self.assertEqual(dialog.selected, 0)
        dialog.set_tags((pi.releases.Release(release.tag, "d" * 40),))
        pi._show_update_selection()
        self.assertFalse(pi._show_settings_page.call_args.kwargs["note"])
        self.assertIsNone(pi._show_settings_page.call_args.kwargs["highlights"])

    def test_notes_are_optional_and_cached_only_for_the_exact_annotation(self):
        sha = "c" * 40
        marker = "notify-" + release.tag
        refs = {release.tag: release.revision, marker: release.revision}
        objects = {**refs, marker: sha}
        with patch.object(notices, "remote_refs", return_value=(objects, refs)), \
                patch.object(notices, "urlopen") as get:
            response = get.return_value.__enter__.return_value
            for bad in (b'{"message":"wrong object"}', b'{"message":', b'null'):
                response.read.return_value = bad
                result = notices.latest("repo", (1, 3, 0))
                self.assertEqual(result.release, release.release)
                self.assertEqual(result.message, "")
            self.result(notices.Notice(release.tag, release.revision, release.message, sha))
            cached = self.reload().current
            get.reset_mock()
            get.side_effect = TimeoutError
            self.assertEqual(notices.latest("repo", (1, 3, 0), cached), cached)
            get.assert_not_called()
            objects[marker] = "d" * 40
            self.assertFalse(notices.latest("repo", (1, 3, 0), cached).message)
            get.assert_called_once()

    def test_cache_damage_development_builds_and_plain_text(self):
        self.cache.parent.mkdir()
        self.cache.write_text("{bad")
        self.assertTrue(self.reload().due(self.now.return_value))
        for label in ("v1.3.0-beta", "deadbee", None, "1.3.0", "notify-v1.3.0"):
            self.assertFalse(self.reload(label).due(self.now.return_value))
        message = "Improved transfers.\n\nMore details.\n-----BEGIN PGP SIGNATURE-----\n..."
        self.assertEqual(notices.Notice("v1.4.0", release.revision, message).notes,
                         ("Improved transfers. More details.",))

    def test_up_to_three_bullets_with_continuation_lines_and_no_signature(self):
        examples = (
            ("- One\n  continued\n\n* Two\n• Three\n- Four", ("One continued", "Two", "Three")),
            ("Release summary\n- One\n- Two\n-----BEGIN SSH SIGNATURE-----\n...", ("One", "Two")),
            ("en: Short notes\nde: Kurze Hinweise", ("Short notes",)),
            ("\n- \n* \n", ()),
        )
        for message, expected in examples:
            with self.subTest(message=message):
                self.assertEqual(notices.Notice(release.tag, release.revision, message).notes, expected)

    def test_six_lines_fit_above_buttons_and_do_not_move_the_menu_rows(self):
        ui = pi.overlays
        text = "A longer change " * 18
        items = (text, text, text)
        for count, groups in ((3, (2,)), (5, ()), (18, ())):
            with self.subTest(count=count):
                row = 0 if groups else count - 1
                options = dict(title="Maintenance", labels=[str(i) for i in range(count)],
                               size=(640, 480), button_labels=pi._menu_buttons(), groups=groups,
                               note="Original note", highlights=ui.Highlights(row, "What's new", items))
                with patch.object(ui, "line", wraps=ui.line) as draw:
                    image = ui.menu(selected=row, **options)
                lines = [call.args for call in draw.call_args_list if call.args[1] == 64]
                self.assertEqual(len(lines), 6)
                self.assertTrue(all(line[3].endswith("…") for line in lines[1::2]))
                self.assertGreater(lines[0][2], 234)
                self.assertLess(lines[-1][2] + 12, ui.FOOTER)
                with patch.object(ui, "_draw_highlights") as render:
                    other = ui.menu(selected=row - 1 if row else 1, **options)
                    render.assert_not_called()
                self.assertTrue((image[ui.FOOTER:] == other[ui.FOOTER:]).all())
                if groups:
                    without = ui.menu(selected=row, **dict(options, highlights=None))
                    self.assertTrue((image[:224] == without[:224]).all())
