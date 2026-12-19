"""A new subscription may use episode history, never another subscription's tasks."""
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.server import Application
from app.state import Store

if __package__:
    from .test_tracker import ReplacementDownloader, Site, WORK, sample_torrent
else:  # unittest discovery with -s tests
    from test_tracker import ReplacementDownloader, Site, WORK, sample_torrent


OLD, NEW = "/old/show", "/new/show"
A, B = "http://qb-a", "http://qb-b"


class ResubscribeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.site = Site()
        self.qb, self.other = ReplacementDownloader(), ReplacementDownloader()
        self.qb.base, self.other.base = A, B
        self.qb.user = self.other.user = "test"
        self.app = Application(self.store, "test", lambda _: self.site,
                               lambda conf: self.qb if conf["qb_url"] == A else self.other)
        self.settings = dict(api_key="test", qb_url=A, qb_user="test", qb_pass="",
                             interval=15, save_path="/downloads")
        self.store.save_config(self.settings)
        self.old = self.store.add_sub(WORK, 1, 1, ["1080p"], OLD)
        self.site.release(1, 1)

    def scan(self):
        self.app.tracker.cycle(self.store.config())

    def resubscribe(self):
        self.app.action("/api/subscription", {"id": self.old, "action": "remove"})
        return self.store.add_sub(WORK, 1, 1, ["2160p"], NEW)

    def test_unsubmitted_retry_reselects_and_belongs_to_new_subscription(self):
        with patch.object(self.site, "torrent", side_effect=Problem("timeout", "colapt_network")):
            self.scan()
        sid = self.resubscribe()
        self.site.release(2, 1, quality="2160p")
        self.scan()
        self.scan()
        self.assertEqual(self.qb.added, [(sample_torrent(2)[1], NEW)])
        self.assertEqual(self.site.issued, [2])
        self.assertEqual(self.store.current(sid)["locked_resolution"], "2160p")
        jobs = self.app.cleanup._rows(sid)
        self.assertEqual([(j["label"], j["state"], j["save_path"]) for j in jobs], [("1", "sent", NEW)])
        self.assertFalse(self.app.cleanup._rows(self.old))
        preview = self.app.action("/api/move", dict(action="preview", id=sid, save_path="/archive/show"))
        self.assertEqual(preview["total"], 1)

    def test_overlap_with_unused_pack_does_not_block_new_single_episodes(self):
        self.site.groups.clear()
        self.site.release(3, "1-2")
        with patch.object(self.site, "torrent", side_effect=Problem("timeout", "colapt_network")):
            self.scan()
        self.store.write("DELETE FROM cleanup_files")  # Simulate a pre-retention reservation.
        self.resubscribe()
        self.site.release(4, 1, quality="2160p")
        self.site.release(5, 2, quality="2160p")
        self.scan()
        self.assertEqual(self.site.issued, [4, 5])
        self.assertEqual([path for _, path in self.qb.added], [NEW, NEW])

    def test_existing_history_deduplicates_without_replacement_or_rename(self):
        self.scan()
        self.qb.events.clear()
        self.qb.items[sample_torrent(1)[1]].update(state="stalledDL", progress=.2, dlspeed=0,
            num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        sid = self.resubscribe()
        self.site.release(2, 1, quality="2160p")
        self.site.release(3, 2, quality="2160p")
        with patch.object(self.app.tracker, "plan_replacement") as plan:
            self.scan()
            plan.assert_not_called()
        self.assertEqual(self.site.issued, [1, 3])
        self.assertEqual([row["label"] for row in self.app.cleanup._rows(sid)], ["2"])
        self.store.write("UPDATE jobs SET replacement_json='{}' WHERE torrent_id=1")
        with patch.object(self.app.tracker, "continue_replacement") as recover:
            self.scan()
            recover.assert_not_called()
        self.assertNotIn("stop", [event[0] for event in self.qb.events])

    def test_uncertain_post_never_resubmits_and_late_receipt_is_read_only(self):
        with patch.object(self.qb, "add", side_effect=Problem("timeout", "network_transient")):
            self.scan()
        self.store.write("UPDATE jobs SET tried=tried-3600")
        sid = self.resubscribe()
        self.site.release(2, 1, quality="2160p")
        self.scan()
        self.assertFalse(self.qb.added)
        self.assertIn("提交结果未确认", self.store.current(sid)["note"])
        h = sample_torrent(1)[1]
        self.qb.items[h] = dict(hash=h, save_path=OLD)
        self.scan()
        self.assertEqual(self.site.issued, [1])
        self.assertFalse(self.qb.events)
        self.assertFalse(self.app.cleanup._rows(sid))
        self.assertEqual(self.store.dashboard()["history"][0]["state"], "existing")
        self.assertFalse(self.store.current(sid)["failed"])

    def test_unconfirmed_old_job_is_not_confirmed_by_a_different_downloader(self):
        with patch.object(self.qb, "add", side_effect=Problem("timeout", "network_transient")):
            self.scan()
        sid = self.resubscribe()
        self.app.action("/api/settings", {**self.settings, "qb_url": B})
        h = sample_torrent(1)[1]
        self.other.items[h] = dict(hash=h, save_path=OLD)
        self.scan()
        self.assertEqual(self.store.dashboard()["history"][0]["state"], "pending")
        self.assertIn("下载器已变化", self.store.current(sid)["note"])
        self.assertFalse(self.other.events)

    def test_removed_mid_fetch_cannot_claim_reused_job_id(self):
        episode = self.site.groups[0]["versions"][0]
        old_sub = self.store.current(self.old)
        job = self.store.reserve(old_sub, episode, {1}, episode["info_hash"], "1")
        sid = self.resubscribe()
        self.assertFalse(self.store.previous_pending(self.store.current(sid), 1))
        replacement = self.store.reserve(self.store.current(sid), episode, {1}, episode["info_hash"], "1")
        self.assertEqual(replacement["id"], job["id"])
        self.assertFalse(self.app.tracker.deliver(job, self.site, self.qb, old_sub))
        self.qb.items[job["hash"]] = dict(hash=job["hash"], save_path=OLD)
        self.assertFalse(self.app.tracker.deliver(job, self.site, self.qb, old_sub))
        self.assertFalse(self.qb.added)
        self.assertEqual(self.store.rows("SELECT tried,state FROM jobs"), [{"tried": 0, "state": "pending"}])

    def test_switch_downloader_during_scan_is_rejected(self):
        started, resume = threading.Event(), threading.Event()
        original = self.site.torrent

        def blocked(rid):
            started.set()
            if not resume.wait(5):
                raise AssertionError("scan did not resume")
            return original(rid)

        with patch.object(self.site, "torrent", side_effect=blocked):
            worker = threading.Thread(target=self.scan)
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                for change in (dict(qb_url=B), dict(qb_user="another")):
                    with self.assertRaises(Problem) as failure:
                        self.app.action("/api/settings", {**self.settings, **change})
                    self.assertEqual(failure.exception.status, 409)
                self.assertEqual(self.store.config(), self.settings)
            finally:
                resume.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.qb.added, [(sample_torrent(1)[1], OLD)])
        self.assertFalse(self.other.added)

    def test_stale_cycle_after_settings_change_skips_old_downloader(self):
        self.app.action("/api/settings", {**self.settings, "qb_url": B})
        self.app.tracker.cycle(self.settings)
        self.assertFalse(self.qb.added)
        self.assertFalse(self.site.issued)
        self.scan()
        self.assertEqual(self.other.added, [(sample_torrent(1)[1], OLD)])
