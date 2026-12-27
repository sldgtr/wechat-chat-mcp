"""Offline regression tests. No host, user database or desktop access."""
import gc
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime
from unittest.mock import Mock, patch


def window(title, hwnd=1):
    return {"hwnd": hwnd, "title": title, "rect": {"width": 900, "height": 600}}


def screen(*texts):
    return {"messages": [{"side": "left", "text": t} for t in texts],
            "header": "new header", "hwnd": 1, "title": "Alice"}


class Offline(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parent
        temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(temp.cleanup)
        self.addCleanup(gc.collect)
        env = patch.dict(os.environ, {"WECHAT_CHAT_DATA": temp.name,
                                    "WECHAT_CHAT_DB_PATH": str(Path(temp.name) / "test.db")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GUIPILOT_TASK", None)
        spec = importlib.util.spec_from_file_location("offline_server", root / "server.py")
        self.s = s = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(s)
        self.capture_screen = s.capture_screen
        self.press_key = s.press_key
        for obj, attr in [(s, "_request"), (s, "focus_chat"), (s, "press_key"),
                          (s, "list_wechat_windows"), (s, "capture_screen"),
                          (s.subprocess, "run"), (s.time, "sleep")]:
            mock = patch.object(obj, attr)
            mock.start()
            self.addCleanup(mock.stop)
        s.list_wechat_windows.return_value = [window("Alice")]
        s.init_db()
        with s.db() as conn:
            for name in ("Alice", "Bob"):
                cid = s.get_contact(conn, name, "old header")["id"]
                s.merge_into_db(conn, cid, screen("old " + name), 1)
        conn.close()
        self.before = self.snapshot()

    def snapshot(self):
        conn = self.s.db()
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    def rebuild(self, **options):
        return self.s.op_backfill("Alice", options.pop("hwnd", None), reset=True,
                                  max_screens=options.pop("max_screens", 1),
                                  restore=options.pop("restore", False), **options)

    def test_health(self):
        s = self.s
        for host in ("gui-pilot", "t3-gui-pilot", "other"):
            s._request.return_value = {"host": host}
            self.assertEqual(s.pilot_healthy(), host != "other")
        s._request.side_effect = OSError()
        self.assertFalse(s.pilot_healthy())

    def test_task_names(self):
        s = self.s
        s.subprocess.run.side_effect = [Mock(returncode=1), Mock(returncode=0)]
        with patch.object(s, "pilot_healthy", side_effect=[False, True]):
            s.ensure_pilot()
        self.assertEqual([c.args[0][-1] for c in s.subprocess.run.call_args_list],
                         ["GUI Pilot Host", "GuiPilot Host"])
        s.subprocess.run.reset_mock(side_effect=True)
        with patch.dict(os.environ, GUIPILOT_TASK="Custom"), patch.object(s, "HOST_TASK", "Custom"):
            s.subprocess.run.return_value.returncode = 1
            with patch.object(s, "pilot_healthy", side_effect=[False, True]):
                s.ensure_pilot()
            s.subprocess.run.assert_called_once()
            self.assertEqual(s.subprocess.run.call_args.args[0][-1], "Custom")

    def test_exact_unique_only(self):
        s = self.s
        wins = [window("Alice B"), window("Bob", 2)]
        s.list_wechat_windows.return_value = wins
        for name in ("Alice", "Missing", " "):
            with self.assertRaises(s.PilotError):
                s.resolve_window(contact=name)
        self.assertEqual(s.resolve_window("2", "alias"), wins[1])
        wins.append(window("ALICE", 3))
        self.assertEqual(s.resolve_window(contact=" Alice "), wins[2])
        wins.append(window("Alice", 4))
        with self.assertRaises(s.PilotError):
            self.rebuild()
        s.focus_chat.assert_not_called()
        self.assertEqual(self.before, self.snapshot())

    def test_main_window(self):
        s = self.s
        for title in ("微信", "Weixin", "WeChat"):
            win = window(title)
            s.list_wechat_windows.return_value = [window("Bob", 2), win]
            with self.assertRaises(s.PilotError):
                s.resolve_window(contact=title)
            self.assertGreater(s._pane_left(win), 0)
            with self.assertRaises(s.PilotError):
                self.rebuild(hwnd=1)
            with self.assertRaises(s.PilotError):
                self.rebuild()
        s.focus_chat.assert_not_called()
        self.assertEqual(self.before, self.snapshot())
        s.capture_screen.return_value = {**screen("new"), "title": "WeChat"}
        self.assertEqual(self.rebuild(allow_main_window=True)["added"], 1)
        s.capture_screen.assert_called_once_with(1, "Alice")

    def test_capture_decodes_snapshot_and_preserves_chinese_time(self):
        from PIL import Image
        s = self.s
        buf = s.io.BytesIO()
        Image.new("RGB", (900, 600), "white").save(buf, format="PNG")
        payload = {
            "window": window("Alice"),
            "imageBase64": s.base64.b64encode(buf.getvalue()).decode("ascii"),
            "ocr": [
                {"text": "2026年12月1日下午3:05", "rect": {"x": 350, "y": 100, "width": 200, "height": 18}},
                {"text": "明天见面", "rect": {"x": 90, "y": 160, "width": 100, "height": 20}},
            ],
        }
        with patch.object(s, "pilot_call", return_value=payload):
            result = self.capture_screen(None, "Alice")
        self.assertEqual(result["messages"][0]["text"], "明天见面")
        self.assertEqual(result["messages"][0]["ts"], "2026-12-01T15:05")

    def test_snapshot_from_replaced_window_is_rejected_before_ocr(self):
        s = self.s
        for other in [window("Bob"), window("Alice", 2)]:
            with patch.object(s, "pilot_call", return_value={"window": other}):
                with self.assertRaisesRegex(s.PilotError, "window changed"):
                    self.capture_screen(1, "Alice")

    def test_stop_paging_as_soon_as_the_window_changes(self):
        s = self.s
        for replacement in [window("Bob"), {**window("Alice"), "pid": 2}]:
            original = {**window("Alice"), "pid": 1}
            s.list_wechat_windows.side_effect = [[original]] * 4 + [[replacement]]
            with patch.object(s, "press_key", self.press_key), patch.object(s, "pilot_call") as send:
                with self.assertRaisesRegex(s.PilotError, "window changed"):
                    self.rebuild()
                self.assertEqual([call.args[0] for call in send.call_args_list], ["gui_keys"] * 2)
                s.capture_screen.assert_not_called()
                self.assertEqual(self.before, self.snapshot())

    def test_reused_handle_cannot_replace_archive_or_redirect_input(self):
        s = self.s
        s.list_wechat_windows.side_effect = [[window("Alice")], [window("Bob")]]
        with self.assertRaisesRegex(s.PilotError, "window changed"):
            self.rebuild()
        s.focus_chat.assert_not_called()
        s.press_key.assert_not_called()
        s.list_wechat_windows.side_effect = None
        s.capture_screen.return_value = {**screen("wrong chat"), "title": "Bob"}
        with self.assertRaisesRegex(s.PilotError, "window changed"):
            self.rebuild(start_at_bottom=False)
        with self.assertRaisesRegex(s.PilotError, "window changed"):
            s.op_backfill("Alice", None, start_at_bottom=False)
        self.assertEqual(self.before, self.snapshot())
        s.list_wechat_windows.return_value = [window("Bob")]
        self.assertEqual(self.rebuild(hwnd=1)["added"], 1)  # explicit archive alias

    def test_false_string_does_not_authorize(self):
        for option in ("reset", "allow_main_window"):
            with self.assertRaises(ValueError):
                self.s.call_tool("chat_backfill", {"contact": "Alice", option: "false"})
        self.s.focus_chat.assert_not_called()

    def test_capture_failure_empty_and_unmerged(self):
        s = self.s
        for later in (s.PilotError("timeout"), screen(), screen("unrelated")):
            s.capture_screen.side_effect = [screen("new"), later]
            with self.assertRaises(s.PilotError):
                self.rebuild(restore=True)
            self.assertEqual(self.before, self.snapshot())
        s.capture_screen.side_effect = [screen("   ")]
        with self.assertRaises(s.PilotError):
            self.rebuild()
        self.assertEqual(self.before, self.snapshot())

    def test_sql_failure_rolls_back(self):
        s = self.s
        s.capture_screen.side_effect = [screen("new"), screen("older", "new")]
        with s.db() as conn:
            conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON messages
                         WHEN NEW.text='older' BEGIN SELECT RAISE(ABORT,'failed'); END""")
        conn.close()
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            self.rebuild(max_screens=2)
        self.assertEqual(before, self.snapshot())

    def test_unverified_restore_rolls_back(self):
        self.s.capture_screen.side_effect = [screen("new"), screen("older", "new"), screen("new")]
        with self.assertRaises(self.s.PilotError):
            self.rebuild(max_screens=2, restore=True)
        self.assertEqual(self.before, self.snapshot())

    def test_incremental_backfill(self):
        self.s.capture_screen.return_value = screen("earlier", "old Alice")
        result = self.s.op_backfill("Alice", None, max_screens=1, restore=False)
        self.assertEqual(result["details"], [{"screen": 1, "added": 1, "mode": "prepend", "total": 2}])

    def test_only_target_replaced(self):
        s = self.s
        s.capture_screen.side_effect = [screen("new"), screen("older", "new"), screen("older", "new")]
        result = self.rebuild(max_screens=2, restore=True)
        self.assertEqual((result["screens"], result["added"]), (2, 2))
        with s.db() as conn:
            rows = conn.execute("SELECT text FROM messages ORDER BY contact_id, position")
            self.assertEqual([r[0] for r in rows], ["older", "new", "old Bob"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 4)
        conn.close()

    def test_times(self):
        now = datetime(2026, 12, 27, 22)
        for label, expected in {
            "下午 3：05": "2026-12-27T15:05", "昨天上午12:00": "2026-12-26T00:00",
            "前天中午12:30": "2026-12-25T12:30", "周六晚上9:00": "2026-12-26T21:00",
            "12月3日下午1:01": "2026-12-03T13:01", "2025年1月1日凌晨12:05": "2025-01-01T00:05",
            "4:00 PM": "2026-12-27T16:00", "25:99": None, "昨天24:00": None,
            "星期一09:78": None, "2月30日13:00": None, "下午13:05": None,
        }.items():
            self.assertTrue(self.s._is_timestamp(label))
            self.assertEqual(self.s._resolve_ts(label, now), expected, label)

    def test_rebuild_preserves_concurrent_capture(self):
        s = self.s
        def capture(*args):
            with s.db() as conn:
                cid = s.get_contact(conn, "Alice")["id"]
                s.merge_into_db(conn, cid, screen("old Alice", "concurrent"), 1)
            conn.close()
            return screen("staged")
        s.capture_screen.side_effect = capture
        with self.assertRaisesRegex(s.PilotError, "changed during reset"):
            self.rebuild()
        with s.db() as conn:
            texts = [r[0] for r in conn.execute("SELECT text FROM messages ORDER BY id")]
        conn.close()
        self.assertEqual(texts, ["old Alice", "old Bob", "concurrent"])

    def test_watch_resolves_contact_for_each_capture(self):
        s = self.s
        with patch.object(s._watch_stop, "wait", side_effect=[False, False, True]):
            s.watch_loop("Alice", 3)
        self.assertEqual(s.capture_screen.call_count, 2)
        for call in s.capture_screen.call_args_list:
            self.assertEqual(call.args[:2], (None, "Alice"))

    def test_stop_timeout(self):
        s = self.s
        thread = s._watch_thread = Mock()
        thread.is_alive.return_value = True
        with patch.object(threading, "Thread") as factory:
            self.assertTrue(s.op_watch("stop")["stopping"])
            thread.join.assert_called_once_with(timeout=3)
            self.assertTrue(s.op_watch("start", "Bob")["running"])
            self.assertIs(s._watch_thread, thread)
            self.assertTrue(s._watch_stop.is_set())
            factory.assert_not_called()
            thread.is_alive.return_value = False
            self.assertFalse(s.op_watch("status")["running"])
            s.op_watch("start", "Alice")
            factory.return_value.start.assert_called_once()
            self.assertFalse(s._watch_stop.is_set())
