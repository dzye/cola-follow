"""The user can invalidate a source without losing history or disturbing seeding."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.clients import Problem
from app.server import Application
from app.state import Store

if __package__:
    from .test_pack_download import PackSite, SelectiveDownloader, WORK, PATH
else:
    from test_pack_download import PackSite, SelectiveDownloader, WORK, PATH


class RetrackTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, COLA_MEDIA_ROOT="", COLA_QB_ROOT=""))
        self.site = PackSite()
        self.qb = SelectiveDownloader(self.site)
        self.restart()
        self.db.save_config({"api_key": "offline"})
        self.sid = self.db.add_sub(WORK, 1, 1, [], PATH)

    def restart(self):
        self.db = Store(self.directory)
        self.app = Application(self.db, "test", lambda _: self.site, lambda _: self.qb)

    def scan(self):
        self.app.tracker.scan(self.db.current(self.sid), self.site, self.qb)

    def prepare(self, n=1, **kwargs):
        items = self.app.action("/api/cleanup", {"id": self.sid, "action": "list"})["items"]
        item = next(i for i in items if i["label"] == str(n) and i["cleanup"]["retrack"])
        return dict(id=self.sid, job_id=item["id"], version=item["cleanup"]["version"], **kwargs)

    def retry(self, data):
        return self.app.action("/api/retrack", data)

    def current(self):
        return {r["n"]: r["torrent_id"] for r in self.db.rows(
            "SELECT e.n,j.torrent_id FROM episodes e JOIN jobs j ON j.id=e.job_id")}

    def test_deleted_task_does_not_requeue_unless_requested_and_wrong_hash_stays_excluded(self):
        self.db.write("UPDATE subscriptions SET start_ep=175 WHERE id=?", (self.sid,))
        old = self.site.release(56147, 175, quality="2160p")
        self.scan()
        self.qb.items.clear()
        self.site.release(12, 175, quality="1080p")
        self.scan()
        self.assertEqual(self.current(), {175: 56147})
        data = self.prepare(175)
        self.retry(data)
        self.assertTrue(self.app.tracker.wake.is_set())
        with self.assertRaises(Problem):
            self.retry(data)
        self.restart()
        alias = self.site.release(13, 175, quality="2160p")
        self.site.details[13]["info_hash"] = old["info_hash"]
        alias["info_hash"] = ""
        self.site.release(14, 176, quality="2160p")
        self.scan()
        self.assertEqual(self.current(), {176: 14})
        self.assertEqual(self.db.dashboard()["subscriptions"][0]["retries"], [{"n": 175, "state": None}])
        self.site.release(15, 175, quality="2160p")
        self.scan()
        self.restart()
        self.scan()
        self.assertEqual(self.site.issued, [56147, 14, 15])
        self.assertEqual(self.current(), {175: 15, 176: 14})
        self.assertTrue(self.qb.added[-1][1].startswith(PATH + "/cola-retry-"))
        self.assertEqual(len(self.db.dashboard()["history"]), 3)

    def test_retained_bad_seed_does_not_block_new_single_or_get_reselected(self):
        old = self.site.release(1, 1)["info_hash"]
        self.scan()
        self.qb.items[old].update(progress=1, state="uploading")
        original = dict(self.qb.items[old])
        self.retry(self.prepare(check=False))
        self.assertFalse(self.app.tracker.wake.is_set())
        self.site.release(2, 1, seeders=0)
        self.site.release(3, 1)
        self.scan()
        self.assertEqual(self.current(), {1: 3})
        self.assertEqual(self.qb.items[old], original)
        self.retry(self.prepare())
        self.scan()
        self.assertEqual(self.current(), {})
        self.assertEqual(len(self.qb.added), 2)
        self.assertEqual(len(self.db.rejected(self.sid)), 2)

    def test_existing_retry_directory_is_never_reused(self):
        self.site.release(1, 1)
        self.scan()
        self.retry(self.prepare())
        release = self.site.release(2, 1)
        job = self.db.reserve(self.db.current(self.sid), release, {1}, release["info_hash"], "1")
        root = Path(self.directory).resolve() / "media"
        folder = root / Path(job["save_path"]).relative_to("/downloads")
        folder.mkdir(parents=True)
        original = folder / "Show - S01E01.mkv"
        original.write_bytes(b"retained")
        with patch.dict(os.environ, COLA_QB_ROOT="/downloads", COLA_MEDIA_ROOT=str(root)):
            with self.assertRaisesRegex(Problem, "专属目录已存在"):
                self.scan()
        self.assertEqual(len(self.qb.added), 1)
        self.assertEqual(original.read_bytes(), b"retained")

    def test_old_pack_keeps_seeding_new_pack_only_selects_one_file(self):
        old = self.site.pack(1, "1-4")
        self.scan()
        old_files = self.qb.files(old)
        with self.assertRaises(Problem):
            self.retry(self.prepare(2, disposition="task"))
        self.retry(self.prepare(2))
        self.qb.events.clear()
        new = self.site.pack(2, "1-4")
        self.restart()
        self.scan()
        self.scan()
        self.assertEqual(self.current(), {1: 1, 2: 2, 3: 1, 4: 1})
        self.assertEqual(self.qb.starts[-1], (new, {"Video/Test.S01E02.mkv"}))
        self.assertEqual(self.qb.files(old), old_files)
        self.assertFalse(any(e[1] == old for e in self.qb.events))
        self.assertEqual(len(self.qb.added), 2)

    def test_task_only_verifies_owner_and_never_deletes_files(self):
        old = self.site.release(1, 1)["info_hash"]
        self.scan()
        data = self.prepare(disposition="task")
        tag = self.qb.items[old]["tags"]
        self.qb.items[old]["tags"] = "foreign"
        with self.assertRaises(Problem):
            self.retry(data)
        self.assertEqual(self.current(), {1: 1})
        self.qb.items[old]["tags"] = tag
        self.qb.lose_remove_ack = True
        self.retry(data)
        self.assertEqual(self.qb.events.count(("remove_keep_files", old)), 1)
        self.assertNotIn(old, self.qb.items)
        self.assertTrue(self.qb.retained)
        self.assertEqual(self.current(), {})

    def test_external_task_can_only_be_retained(self):
        value = self.site.release(7, 1)["info_hash"]
        self.qb.items[value] = dict(hash=value, state="uploading", progress=1, save_path="/external")
        self.scan()
        for disposition in ("task", "files"):
            with self.assertRaises(Problem):
                self.retry(self.prepare(disposition=disposition))
        self.retry(self.prepare())
        self.scan()
        self.assertEqual(self.current(), {})
        self.assertIn(value, self.qb.items)
        self.assertFalse(self.qb.events)

    def test_rejected_seed_is_not_an_automatic_swap_candidate(self):
        old = self.site.release(1, 1, seeders=30)["info_hash"]
        self.scan()
        self.retry(self.prepare(disposition="task"))
        fresh = self.site.release(2, 1)["info_hash"]
        self.scan()
        self.qb.items[fresh].update(state="stalledDL", num_complete=0, num_seeds=0, dlspeed=0, last_activity=1)
        self.scan()
        self.assertEqual(self.current(), {1: 2})
        self.assertNotIn(old, self.qb.items)
        self.assertEqual(self.site.issued, [1, 2])

    def test_busy_stale_or_paused_subscription(self):
        self.site.release(1, 1)
        self.scan()
        data = self.prepare()
        self.app.tracker.scanning.add(self.sid)
        with self.assertRaises(Problem):
            self.retry(data)
        self.app.tracker.scanning.clear()
        with self.assertRaises(Problem):
            self.retry(dict(data, version="stale"))
        self.app.action("/api/subscription", {"id": self.sid, "action": "pause"})
        self.retry(data)
        self.assertFalse(self.app.tracker.wake.is_set())
        self.assertFalse(self.db.current(self.sid)["active"])
        self.assertEqual(self.current(), {})

    def test_lost_acknowledgment_after_retrack_is_not_a_second_download(self):
        self.site.release(1, 1)
        self.scan()
        self.retry(self.prepare())
        self.site.release(2, 1)
        self.qb.lose_ack = True
        with self.assertRaises(Problem):
            self.scan()
        self.restart()
        self.scan()
        self.assertEqual(len(self.qb.added), 2)
        self.assertEqual(self.current(), {1: 2})
        self.assertEqual(self.db.dashboard()["subscriptions"][0]["retries"], [{"n": 1, "state": "sent"}])
