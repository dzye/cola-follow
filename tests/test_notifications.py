"""Notification delivery and state transitions, without real services or user data."""
import json
import tempfile
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.notifications import EVENTS, Notifications, endpoint, send_wxpush, settings
from app.server import Application
from app.state import Store

if __package__:
    from .test_tracker import PATH, WORK, ReplacementDownloader, Site
else:
    from test_tracker import PATH, WORK, ReplacementDownloader, Site


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.store.save_config({"qb_url": "http://qb", "api_key": "offline"})
        self.qb = ReplacementDownloader()
        self.site = Site()
        self.app = Application(self.store, "offline", lambda _: self.site, lambda _: self.qb)
        self.sub = self.store.current(self.store.add_sub(WORK, 1, 1, [], PATH))
        self.alerts = self.app.notifications
        self.data = dict(enabled=True, url="http://wxpush:3939/wxsend", token="test-secret",
                         hide_title=False, events=list(EVENTS))

    def enable(self, **changes):
        self.app.action("/api/notifications/save", {**self.data, **changes})

    def history(self):
        return self.app.action("/api/notifications", {})["history"]

    def job(self, n, state="sent", value=None, **data):
        key = value or f"{n:040x}"
        job = self.store.reserve(self.sub, {"id": n, "release_name": "test"}, {n}, key, str(n))
        self.store.write("UPDATE jobs SET state=? WHERE id=?", (state, job["id"]))
        self.qb.items[key] = dict(hash=key, state="downloading", progress=.2, dlspeed=0) | data
        return job

    def test_disabled_and_manual_dry_run(self):
        self.job(1)
        with patch.object(self.qb, "find_many") as lookup, patch("app.notifications.send_wxpush") as send:
            self.alerts.observe()
            self.alerts.service("qb_error", True, immediate=True)
            self.assertFalse(self.alerts.deliver_one())
            lookup.assert_not_called()
            self.app.action("/api/notifications/test", {**self.data, "events": []})
            send.assert_called_once()
        cfg = self.app.action("/api/notifications", {})
        self.assertFalse(cfg["has_token"] or cfg["enabled"])
        self.assertNotIn("test-secret", str(cfg))

    def test_saved_credentials_never_forwarded_to_another_host(self):
        self.enable()
        self.enable(token="", url="http://wxpush:3939/")
        for address in ("https://other", "http://wxpush@other", "http://wxpush:3939/?id=token",
                        "https://a/#secret", "http://host/other", "file:///a", "http://a:99999"):
            with self.assertRaises(Problem):
                self.enable(token="", url=address)
        with self.assertRaises(Problem):
            self.enable(events=["bad"])
        with self.assertRaises(Problem):
            self.enable(token="oops\r\nTransfer-Encoding:")
        self.assertEqual(endpoint("http://WXPush:3939/wxsend/"), "http://wxpush:3939")
        self.assertNotIn("test-secret", str(self.app.dashboard()))
        self.assertNotIn("test-secret", str(self.app.action("/api/notifications", {})))

    def test_ignores_history_pending_external_cleaned_pauses_and_restart(self):
        self.job(1, progress=1)
        old = self.job(2)
        self.job(3, "existing", progress=1)
        self.job(4, "pending", progress=1)
        self.job(5, "cleaned", progress=1)
        self.enable()
        self.alerts.observe()
        self.assertFalse(self.history())
        self.qb.items[old["hash"]]["progress"] = 1
        self.store.write("UPDATE subscriptions SET active=0")
        self.alerts.observe()
        Notifications(self.store, lambda _: self.qb).observe()
        self.assertEqual([m["title"] for m in self.history()], ["测试剧 第1季 第2集 · 下载完成"])
        with patch.object(self.qb, "find_many") as lookup:
            self.alerts.observe()
            lookup.assert_not_called()
        self.assertFalse(self.qb.events)

    def test_submission_on_tracker_confirmation_including_timeout(self):
        self.enable()
        self.site.release(1, 1)
        self.qb.lose_ack = True
        self.app.tracker.cycle(self.store.config())
        self.alerts.observe()
        self.assertEqual([], self.history())
        self.app.tracker.cycle(self.store.config())
        self.alerts.observe()
        self.alerts.observe()
        self.assertEqual([m["title"] for m in self.history()], ["测试剧 第1季 第1集 · 已提交下载"])
        self.assertEqual(len(self.qb.added), 1)

    def test_pack_is_file_based_grouped_and_selected_only(self):
        self.enable()
        h = "a" * 40
        self.qb.file_lists[h] = []
        for n in [1, 2, 4, 5, 6]:
            job = self.job(n, value=h, progress=1)
            file = dict(index=n, name=f"{n}.mkv", size=100)
            self.store.write("UPDATE jobs SET pack_json=? WHERE id=?", (json.dumps(file), job["id"]))
            self.qb.file_lists[h].append(dict(file, progress=1 if n != 5 else .4, priority=int(n != 6)))
        self.alerts.observe()
        self.assertEqual(len(self.history()), 2)
        self.assertIn("第1–2、4集 · 下载完成", self.history()[0]["title"])
        self.qb.file_lists[h][3]["progress"] = 1
        self.alerts.observe()
        self.assertEqual(len(self.history()), 3)
        self.assertIn("第5集 · 下载完成", self.history()[0]["title"])

    def test_one_stall_then_recovery_cancels_retry(self):
        self.enable(events=["stalled"])
        job = self.job(1)
        self.job(2, **{"progress": .4})
        self.qb.items[f"{2:040x}"]["state"] = "queuedDL"
        with patch("app.notifications.time.time") as clock:
            for minute in range(35):
                clock.return_value = 10000 + 60 * minute
                self.alerts.observe()
                self.assertEqual(len(self.history()), int(minute >= 30))
            self.qb.items[job["hash"]]["progress"] = .3
            self.alerts.observe()
            self.assertFalse(self.history())

    def test_disabled_privacy_and_new_recipient_do_not_replay(self):
        self.enable(hide_title=True)
        self.job(1, progress=1)
        self.alerts.observe()
        self.assertNotIn("测试剧", str(self.history()))
        self.enable(url="http://other", token="different")
        self.assertFalse(self.alerts.deliver_one())
        self.enable(enabled=False)
        self.job(2, progress=1)
        self.enable()
        self.alerts.observe()
        self.assertFalse(self.history())

    def test_change_recipient_between_dequeue_and_settings_read(self):
        self.enable()
        self.alerts.service("qb_error", True, immediate=True)

        def switch_recipient(db):
            with patch("app.notifications.settings", settings):
                self.enable(url="http://other", token="different", hide_title=True)
            return settings(db)

        with patch("app.notifications.settings", switch_recipient), patch("app.notifications.send_wxpush") as send:
            self.assertTrue(self.alerts.deliver_one())
            self.assertEqual(send.call_args.args[:2], ("http://wxpush:3939", "test-secret"))
        self.assertFalse(self.alerts.deliver_one())
        self.assertEqual(self.app.action("/api/notifications", {})["url"], "http://other")

    def test_no_stale_completion_across_swap_or_removal(self):
        self.enable()
        job = self.job(1)
        self.alerts.observe()
        original = self.qb.find_many

        def switch(hashes):
            self.store.write("UPDATE jobs SET hash=?", ("d" * 40,))
            return original(hashes)
        self.qb.items[job["hash"]]["progress"] = 1
        with patch.object(self.qb, "find_many", side_effect=switch):
            self.alerts.observe()
        self.qb.items["d" * 40] = dict(state="checkingUP", progress=1)
        self.alerts.observe()
        self.assertEqual(len(self.history()), 1)
        self.store.write("UPDATE subscriptions SET removed=1")
        self.qb.items["d" * 40]["state"] = "uploading"
        self.alerts.observe()
        self.assertEqual(len(self.history()), 1)

    def test_deduplication_recovery_and_retry_delays(self):
        self.enable()
        job = self.job(1)
        for _ in range(2):
            self.alerts.service("qb_error", True)
            self.alerts.replacement(job, "换源失败", immediate=False)
        self.assertFalse(self.history())
        for _ in range(3):
            restarted = Notifications(self.store, lambda _: self.qb)
            restarted.service("qb_error", True)
            restarted.replacement(job, "换源失败", immediate=False)
        self.assertEqual(len(self.history()), 2)
        self.alerts.replacement(job, None)
        with patch("app.notifications.send_wxpush", side_effect=Problem("连接失败", "retry")):
            self.assertTrue(self.alerts.deliver_one())
            self.assertFalse(self.alerts.deliver_one())
        self.assertEqual(self.history()[0]["status"], "等待重试")
        self.alerts.service("qb_error", False)
        self.assertFalse(self.history())
        self.alerts.service("qb_error", True, immediate=True)
        with patch("app.notifications.send_wxpush") as send:
            self.assertTrue(self.alerts.deliver_one())
            self.assertFalse(self.alerts.deliver_one())
            send.assert_called_once()
        self.assertEqual(self.history()[0]["status"], "已受理")

    def test_post_rejects_invalid_success_and_never_sends_credentials_in_url(self):
        with patch("app.notifications.request.build_opener") as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"msg":"token=private"}'
            with self.assertRaises(Problem) as raised:
                send_wxpush("http://wxpush", "private", "t", "c")
            self.assertNotIn("private", str(raised.exception))
            req = build.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "http://wxpush/wxsend")
            self.assertEqual(json.loads(req.data), {"title": "t", "content": "c"})
