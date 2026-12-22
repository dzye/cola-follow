"""Season progress is derived from completed downloads, separate from coverage."""
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.server import Application
from app.state import Store

if __package__:
    from .test_tracker import PATH, WORK, ReplacementDownloader, Site
else:
    from test_tracker import PATH, WORK, ReplacementDownloader, Site


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.store.save_config({"qb_url": "http://qb.invalid", "api_key": "test"})
        self.site, self.qb = Site(), ReplacementDownloader()
        self.app = Application(self.store, "offline", lambda _: self.site, lambda _: self.qb)
        self.sub = self.store.current(self.store.add_sub(WORK, 1, 1, [], PATH))
        self.value = "a" * 40
        self.qb.items[self.value] = dict(hash=self.value, state="stalledUP", progress=1)
        self.files = self.qb.file_lists[self.value] = [
            dict(name=f"示例剧/Example.Show.2026.S01E{n:02d}.2160p.30fps.WEB-DL.mp4",
                 size=1024, priority=1, index=n - 1, progress=1) for n in range(1, 5)]

    def manual(self):
        with self.store.db() as db:
            db.executemany("INSERT INTO manual_episodes VALUES(?,1,?,?)",
                           ((WORK["media_id"], n, self.value) for n in range(1, 5)))

    def job(self, n, state="sent", value=None, progress=1, qb_state="stalledUP"):
        key = value or f"{n:040x}"
        job = self.store.reserve(self.sub, {"id": n, "release_name": "test"}, {n}, key, str(n))
        self.store.write("UPDATE jobs SET state=? WHERE id=?", (state, job["id"]))
        if qb_state:
            self.qb.items[key] = dict(hash=key, progress=progress, state=qb_state)

    def read(self, expected, status="ready"):
        def page():
            return self.app.action("/api/dashboard", {"history": {"query": "hide-all-history"}})
        self.app.tracker.download_attempted = 0
        page()
        deadline = time.monotonic() + 2
        while self.app.tracker.download_refreshing and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(self.app.tracker.download_refreshing)
        result = page()
        self.assertNotIn("_sources", result)
        self.assertNotIn(self.value, json.dumps(result))
        self.assertFalse(result["history"])
        rows = {s["id"]: s for s in result["subscriptions"]}
        sub = rows[self.sub["id"]]
        self.assertEqual(sub["download_status"], status)
        self.assertEqual(sub["downloaded_episodes"], expected)
        self.assertEqual(sub["downloaded"], len(expected))
        return sub

    def test_rejected_episode_is_not_counted_from_the_same_observed_pack(self):
        self.job(2, state="existing", value=self.value)
        self.store.observe_packs(self.sub, {self.value: {1, 2, 3, 4}})
        self.read([1, 2, 3, 4])
        old = self.app.dashboard()["history"][0]
        request = dict(id=self.sub["id"], job_id=old["id"], version=old["cleanup"]["version"])
        self.app.action("/api/retrack", request)
        self.read([1, 3, 4])
        self.job(2, progress=0.4, qb_state="downloading")
        self.assertEqual(self.read([1, 3, 4])["retries"][0]["download"], "downloading")
        self.qb.items[f"{2:040x}"].update(progress=1, state="uploading")
        self.assertEqual(self.read([1, 2, 3, 4])["retries"][0]["download"], "complete")
        result = self.app.action("/api/dashboard", {"history": {"query": "S01E02"}})
        self.assertEqual({j["state"] for j in result["history"]}, {"invalid", "sent"})

    def test_migrated_pack_without_new_scan_overlapping_and_missing_old_submissions(self):
        self.job(1, qb_state="checkingUP")
        self.job(2, qb_state=None)
        self.job(3)
        self.manual()
        self.files.append(dict(name="Sample.mkv", index=4, size=100, progress=1, priority=0))
        self.store.write("UPDATE subscriptions SET active=0")
        row = self.read([1, 2, 3, 4])
        self.assertEqual((row["queued"], row["downloaded_label"]), (3, "1–4"))
        self.qb.items.pop(self.value)
        self.read([3], "checking")
        self.assertEqual(self.store.covered(self.sub), {1, 2, 3, 4})

    def test_partial_pack_same_hash_as_old_single_is_not_wholly_complete(self):
        self.job(1, "existing", self.value)
        self.manual()
        self.files[0]["priority"] = 0
        self.files[2]["progress"] = .8
        with patch.object(self.qb, "files", wraps=self.qb.files) as files:
            self.assertEqual(self.read([2, 4])["downloaded_label"], "2、4")
            files.assert_called_once_with(self.value)
        self.qb.items[self.value].update(state="downloading", progress=.9)
        self.files[2]["progress"] = 1
        self.read([2, 3, 4])

    def test_pending_cleaned_incomplete_and_missing_do_not_count(self):
        self.job(1, "existing", qb_state="stoppedUP")
        self.job(2, "pending")
        self.job(3, "cleaned")
        self.job(4, progress=.99, qb_state="downloading")
        self.job(5, qb_state="missingFiles")
        self.job(6, qb_state=None)
        self.job(7)
        self.read([1, 7])
        self.assertEqual(self.store.covered(self.sub), set(range(1, 8)))

    def test_uncertain_pack_or_offline_downloader_is_not_a_confirmed_zero(self):
        self.manual()
        with patch.object(self.qb, "find_many", side_effect=Problem("offline")):
            self.read([], "unavailable")
        with patch.object(self.qb, "files", side_effect=Problem("offline")):
            self.read([], "unavailable")
        self.files[3]["name"] = "S02E04.mp4"
        self.read([], "unavailable")
        self.files[3]["name"] = "S01E01.mp4"
        self.read([], "unavailable")

    def test_long_season_batches_queries_and_does_not_reuse_another_downloaders_status(self):
        for n in range(1, 94):
            self.job(n)
        with patch.object(self.qb, "find_many", wraps=self.qb.find_many) as requests:
            row = self.read(list(range(1, 94)))
            self.assertEqual(row["downloaded_label"], "1–93")
            self.assertEqual([len(call.args[0]) for call in requests.call_args_list], [80, 13])
        self.store.save_config({"qb_url": "http://other.invalid", "api_key": "test"})
        self.qb.items.clear()
        row, = self.app.dashboard()["subscriptions"]
        self.assertEqual(row["download_status"], "checking")
        self.assertEqual(row["downloaded"], 0)
        self.read([])

    def test_pre_start_pack_seen_at_scan_is_display_only_across_restart(self):
        self.store.write("UPDATE subscriptions SET start_ep=10")
        release = self.site.release(11, "1-4")
        release.update(info_hash=self.value, download_allowed=False)
        unknown = self.site.release(12, "1-4")
        unknown.pop("info_hash")
        with patch.object(self.site, "detail", side_effect=AssertionError("unexpected site request")):
            self.app.tracker.scan(self.sub, self.site, self.qb)
        self.assertFalse(self.store.covered(self.sub))
        self.assertFalse(self.store.rows("SELECT 1 FROM cleanup_files"))
        self.assertFalse(self.qb.events)
        self.store.add_sub(WORK, 2, 1, [], PATH)
        self.store.add_sub({**WORK, "media_id": "other"}, 1, 1, [], PATH)
        self.app = Application(Store(self.store.root), "test", None, lambda _: self.qb)
        self.read([1, 2, 3, 4])
        self.assertEqual([s["downloaded"] for s in self.app.dashboard()["subscriptions"]], [0, 0, 4])
        unknown["download_allowed"] = False  # No tracking candidates, only the optional display lookup.
        with patch.object(self.qb, "find_many", side_effect=Problem("offline")):
            self.app.tracker.scan(self.sub, self.site, self.qb)
        self.assertFalse(self.store.current(self.sub["id"])["failed"])
