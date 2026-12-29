"""One-shot movie tracking reuses the observer without taking ownership of qB."""
from contextlib import redirect_stdout
import io
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.clients import Problem
from app.manual_downloads import MovieDownloads
from app.notifications import Notifications
from app.progress import DownloadProgress
from app.replacement import downloader
from app.state import Store
from app.tracker import query_downloads

if __package__:
    from .test_tracker import PATH, WORK, ReplacementDownloader
else:
    from test_tracker import PATH, WORK, ReplacementDownloader


class MovieAlertTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.store.save_config({"qb_url": "http://qb.invalid", "api_key": "offline"})
        self.qb = ReplacementDownloader()
        self.alerts = Notifications(self.store, lambda _: self.qb)

    def enable(self, events=("sent", "complete", "stalled"), **changes):
        cfg = dict(url="http://wxpush:3939", token="offline", enabled=True, events=list(events))
        self.alerts.action("save", {**cfg, **changes})

    def movie(self, n=1, *, state="sent", notify=True, progress=.1, title="电影名", owner=None):
        value, tag = f"{n:040x}", f"colafollow-{n:032x}"
        self.store.write("""INSERT INTO manual_downloads
            (id,media_id,title,year,torrent_id,release_name,hash,save_path,downloader,tag,notify,state,created,updated)
            VALUES(?,?,?,'2024',?,'token=sensitive',?,'/path/private',?,?,?,?,1,1)""",
            (n, f"media-{n}", title, n, value, owner or downloader(self.qb), tag, notify, state))
        self.qb.items[value] = dict(hash=value, state="downloading", progress=progress, dlspeed=0,
                                   tags=f"other, {tag}")
        return self.qb.items[value]

    def queue(self):
        return self.store.rows("SELECT topic,title,content FROM notification_outbox ORDER BY id")

    def done(self):
        return [row["id"] for row in self.store.rows(
            "SELECT id FROM manual_downloads WHERE completed IS NOT NULL ORDER BY id")]

    def test_disabled_still_records_completion_without_notifying_or_touching_qb(self):
        self.movie(progress=1)
        active = self.movie(2)
        self.movie(3, state="pending", progress=1)
        self.movie(4, state="failed", progress=1)
        with patch.object(self.qb, "find_many", wraps=self.qb.find_many) as lookup:
            self.alerts.observe()
            lookup.assert_called_once_with(sorted(self.qb.items)[:2])
            active["progress"] = 1
            self.alerts.observe()
            lookup.assert_called_with([active["hash"]])
            self.alerts.observe()
            self.assertEqual(lookup.call_count, 2)
        self.assertEqual(self.done(), [1, 2])
        self.assertFalse(self.queue())
        self.assertFalse(self.qb.events)

    def test_notify_checkbox_only_affects_completion_and_survives_restart(self):
        self.enable()
        one = self.movie()
        two = self.movie(2, notify=False)
        self.alerts.observe()
        one["progress"] = two["progress"] = 1
        Notifications(self.store, lambda _: self.qb).observe()
        self.alerts.observe()
        rows = self.queue()
        self.assertCountEqual([r["topic"] for r in rows], ["sent:movie:1", "sent:movie:2", "complete:movie:1"])
        self.assertIn("电影名（2024） · 下载完成", rows[-1]["title"])
        self.assertNotIn("季", str(rows))
        self.assertNotIn("sensitive", str(rows))
        self.assertNotIn("/path/", str(rows))
        self.assertEqual(self.done(), [1, 2])
        self.assertFalse(self.store.rows("SELECT * FROM jobs"))
        self.assertFalse(self.store.rows("SELECT * FROM notification_movies"))

    def test_confirmation_after_timeout_and_privacy(self):
        self.enable(hide_title=True)
        self.movie(state="pending", progress=1)
        self.alerts.observe()
        self.assertFalse(self.queue())
        self.store.write("UPDATE manual_downloads SET state='sent'")
        with patch.object(self.qb, "find_many", side_effect=Problem("offline")):
            self.alerts.observe()
        self.assertFalse(self.done())
        self.alerts.observe()
        self.assertEqual([r["title"] for r in self.queue()], ["电影 · 已提交下载", "电影 · 下载完成"])

    def test_global_switches_suppress_old_events_and_untrusted_titles(self):
        self.movie(progress=1)
        active = self.movie(2, title="https://example.invalid/token=x")
        self.enable(["complete"])
        self.alerts.observe()
        self.assertEqual(self.done(), [1])
        self.assertFalse(self.queue())
        active["progress"] = 1
        self.alerts.observe()
        self.assertEqual([r["title"] for r in self.queue()], ["电影 · 下载完成"])
        self.enable(["qb_error"])
        self.movie(3, progress=1)
        four = self.movie(4)
        self.alerts.observe()
        self.assertEqual(self.done(), [1, 2, 3])
        four["progress"] = 1
        self.enable()
        self.alerts.observe()
        self.assertFalse(self.queue())
        self.assertEqual(self.done(), [1, 2, 3, 4])
        self.enable(enabled=False)
        self.movie(5, progress=1)
        self.enable()
        self.alerts.observe()
        self.assertFalse(self.queue())

    def test_readded_movie_does_not_inherit_ownership_or_affect_episode(self):
        self.enable(["complete"])
        row = self.movie(progress=1)
        row["tags"] = "other, " + row["tags"].split(", ")[1] + "-copy"
        self.movie(2, progress=1, owner="another-instance")
        sub = self.store.current(self.store.add_sub(WORK, 1, 1, [], PATH))
        self.store.reserve(sub, {"id": 3, "release_name": "test"}, {1}, row["hash"], "1")
        self.store.write("UPDATE jobs SET state='sent'")
        with patch.object(self.qb, "find_many", wraps=self.qb.find_many) as lookup:
            self.alerts.observe()
            lookup.assert_called_once_with([row["hash"]])
        self.assertFalse(self.done())
        self.assertEqual([r["title"] for r in self.queue()], ["测试剧 第1季 第1集 · 下载完成"])

    def test_stall_is_once_per_incident_and_recovery_cancels_retry(self):
        self.enable(["stalled"])
        row = self.movie(notify=False)
        self.movie(2)["state"] = "queuedDL"
        self.movie(3)["state"] = "pausedDL"
        with patch("app.notifications.time.time") as clock:
            for minute in range(35):
                clock.return_value = 10000 + 60 * minute
                self.alerts.observe()
                self.assertEqual(len(self.queue()), int(minute >= 30))
        self.assertEqual(self.queue()[0]["topic"], "stalled:movie:1:" + row["hash"])
        row["progress"] = .2
        self.alerts.observe()
        self.assertFalse(self.queue())

    def test_ignore_stale_observation_after_failed_submission(self):
        self.enable()
        self.movie(progress=1)
        original = self.qb.find_many

        def fail(hashes):
            self.store.write("UPDATE manual_downloads SET state='failed'")
            return original(hashes)

        with patch.object(self.qb, "find_many", side_effect=fail):
            self.alerts.observe()
        self.assertFalse(self.done())
        self.assertFalse(self.queue())

    def test_pending_reconciliation_failure_does_not_block_sampling(self):
        self.movie(progress=1)
        self.alerts.reconcile_movies = Mock(side_effect=Problem("sensitive"))
        with patch.object(self.alerts.wake, "wait", side_effect=StopIteration), redirect_stdout(io.StringIO()) as log:
            with self.assertRaises(StopIteration):
                self.alerts.observe_loop()
        self.alerts.reconcile_movies.assert_called_once_with()
        self.assertNotIn("sensitive", log.getvalue())
        self.assertEqual(self.done(), [1])

    def test_pending_reconciled_before_poll_emits_each_event_once(self):
        self.enable()
        self.movie(state="pending", progress=1)
        self.alerts.reconcile_movies = MovieDownloads(self.store, lambda _: self.qb, None).reconcile
        with patch.object(self.alerts.wake, "wait", side_effect=[False, StopIteration]):
            with self.assertRaises(StopIteration):
                self.alerts.observe_loop()
        self.assertEqual([r["topic"] for r in self.queue()], ["sent:movie:1", "complete:movie:1"])
        self.assertEqual(self.done(), [1])
        self.assertFalse(self.qb.events)

    def test_dashboard_can_lookup_tag_without_disclosing_it(self):
        row = self.movie(progress=1)
        key = (row["hash"], row["tags"].split(", ")[1])
        job = dict(hash=row["hash"], state="sent", source="manual", cleanup=None, tag=key[1])
        progress = DownloadProgress({"history": [job], "_sources": []})
        self.assertEqual(progress.tagged, {key})
        statuses = query_downloads(self.qb, [row["hash"]], progress)
        self.assertEqual(statuses[key]["kind"], "complete")
        self.assertNotIn("tags", statuses[key])
        row["tags"] = ""
        statuses = query_downloads(self.qb, [row["hash"]], progress)
        self.assertEqual(statuses[key]["kind"], "missing")
        self.assertEqual(statuses[row["hash"]]["kind"], "complete")
