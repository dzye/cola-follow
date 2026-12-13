import hashlib
import io
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from app.clients import Cola, Problem
from app.episodes import coverage, episode_range
from app.metainfo import verify_torrent
from app.server import Application
from app.state import Store
from app.tracker import Tracker, download_status


WORK = {"media_id": "rc-demo", "title": "测试剧", "year": 2026, "original_title": "Test Series",
        "category": "tv", "episode_count": None, "series": {"season_number": 1}, "douban_id": "987"}
PATH = "/downloads/电视剧/测试剧"


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(value.items())) + b"e"
    return str(len(value)).encode() + b":" + value


def sample_torrent(release_id):
    content = f"Cola Follow test fixture {release_id}\n".encode()
    info = {b"name": f"Cola.Test.{release_id}.txt".encode(), b"length": len(content),
            b"piece length": 16384, b"pieces": hashlib.sha1(content).digest(), b"private": 1}
    return bencode({b"info": info}), hashlib.sha1(bencode(info)).hexdigest(), content


class Site:
    def __init__(self):
        self.groups, self.details, self.issued, self.broken_page = [], {}, [], 0

    def release(self, rid, episodes, season=1, media=WORK, later=False, quality="1080p", seeders=2):
        stamp = time.time() + (300 if later else -300)
        version = {"id": rid, "release_name": f"Test.S{season:02d}.E{episodes}.{quality}",
                   "media_id": media["media_id"], "resolution": quality, "info_hash": sample_torrent(rid)[1],
                   "release_scope": {"category": "tv", "season": str(season), "episodes": str(episodes)},
                   "seeders": seeders, "status": "approved", "publication_stage": "published", "download_allowed": True,
                   "published_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}
        self.details[rid] = dict(version)
        self.groups.append({"media": media, "versions": [version]})
        return version

    def page(self, params, page, size=50):
        if page == self.broken_page:
            raise Problem("模拟分页请求中断")
        if params["view"] == "media":
            return {"items": [{"media": WORK, "versions": []}], "total_pages": 1}
        return {"items": self.groups[(page-1)*2:page*2], "total_pages": (len(self.groups)+1)//2}

    def detail(self, rid):
        return self.details[rid]

    def torrent(self, rid):
        self.issued.append(rid)
        return sample_torrent(rid)[0]


class Downloader:
    def __init__(self):
        self.items, self.added, self.lose_ack = {}, [], False

    def login(self):
        pass

    def find(self, info_hash):
        return self.items.get(info_hash)

    def add(self, data, path):
        hash_value = hashlib.sha1(data[7:-1]).hexdigest()
        self.items[hash_value] = {"hash": hash_value, "save_path": path}
        self.added.append((hash_value, path))
        if self.lose_ack:
            raise Problem("模拟提交后断线")


class TrackerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(tmp.name)
        self.site, self.qb = Site(), Downloader()
        self.make_tracker()

    def make_tracker(self):
        self.tracker = Tracker(self.db, lambda _: self.site, lambda _: self.qb)

    def sub(self, start=None, resolution=""):
        return self.db.add_sub(WORK, 1, start, resolution, PATH)

    def scan(self):
        self.tracker.cycle({"api_key": "test"})

    def test_future_baseline_and_different_editions(self):
        self.site.release(1, 1)
        self.site.release(2, 2)
        self.site.release(3, 3)
        sub = self.sub()
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 4)
        self.assertEqual(self.qb.added, [])
        self.site.release(4, 4, later=True)
        self.site.release(5, 4, later=True, seeders=5)
        self.site.release(6, 3, later=True)
        self.site.release(7, 5, season=2, later=True)
        self.site.release(8, 6, media={**WORK, "media_id": "same-name"}, later=True)
        self.scan()
        self.make_tracker()
        self.scan()
        self.assertEqual(self.site.issued, [5])
        self.assertEqual(self.qb.added, [(sample_torrent(5)[1], PATH)])

    def test_episode_published_during_setup_is_kept(self):
        self.site.release(1, 1)
        self.sub()
        self.site.release(2, 2, later=True)
        self.scan()
        self.assertEqual(self.site.issued, [2])

    def test_incomplete_first_scan_does_not_advance(self):
        for n in (1, 2, 3):
            self.site.release(n, n)
        sub = self.sub()
        self.site.broken_page = 2
        self.scan()
        self.assertIsNone(self.db.current(sub)["start_ep"])
        self.assertTrue(self.db.current(sub)["failed"])
        self.assertEqual(self.qb.added, [])
        self.site.broken_page = 0
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 4)

    def test_transient_failure_keeps_pending_job_and_recovery_does_not_duplicate(self):
        sub = self.sub(1)
        self.site.release(1, 1)
        with patch.object(self.site, "torrent", side_effect=Problem("连接超时", "network_transient")):
            for count in range(1, 4):
                self.scan()
                current = self.db.current(sub)
                self.assertTrue(current["failed"])
                self.assertEqual(current["retry_count"], count)
                self.assertIn("下次检查将自动重试", current["note"])
                self.assertEqual(self.db.dashboard()["history"][0]["state"], "pending")
        self.scan()
        self.scan()
        current = self.db.current(sub)
        self.assertFalse(current["failed"])
        self.assertEqual(current["retry_count"], 0)
        self.assertEqual(len(self.qb.added), 1)
        self.assertEqual(self.db.dashboard()["history"][0]["state"], "sent")

    def test_torrent_network_failure_does_not_block_other_episodes(self):
        sub = self.sub(1)
        self.site.release(1, 1)
        self.site.release(2, 2)
        original_torrent = self.site.torrent
        def flaky_torrent(rid):
            if rid == 1:
                raise Problem("连接 COLAPT 超时", "colapt_network")
            return original_torrent(rid)

        with patch.object(self.site, "torrent", side_effect=flaky_torrent):
            self.scan()
        history = {row["label"]: row["state"] for row in self.db.dashboard()["history"]}
        self.assertEqual(history, {"1": "pending", "2": "sent"})
        self.assertEqual(self.db.current(sub)["retry_count"], 1)
        self.assertIn("下次检查将自动重试", self.db.current(sub)["note"])
        self.scan()
        self.scan()
        self.assertEqual(len(self.qb.added), 2)
        self.assertEqual(self.db.current(sub)["retry_count"], 0)
        self.assertTrue(all(row["state"] == "sent" for row in self.db.dashboard()["history"]))

    def test_persistent_torrent_network_failure_is_bounded_per_cycle(self):
        self.sub(1)
        for rid in range(1, 6):
            self.site.release(rid, rid)
        with patch.object(self.site, "torrent", side_effect=Problem("连接超时", "colapt_network")) as download:
            self.scan()
        self.assertEqual(download.call_count, 2)
        self.assertEqual(len(self.db.dashboard()["history"]), 2)
        self.assertEqual(self.qb.added, [])

    def test_history_survives_lost_ack_and_removed_listing(self):
        self.sub(1)
        self.site.release(7, 1)
        self.qb.lose_ack = True
        self.scan()
        self.assertEqual(self.db.dashboard()["history"][0]["state"], "pending")
        self.site.groups.clear()
        self.make_tracker()
        self.scan()
        self.assertEqual(self.db.dashboard()["history"][0]["state"], "sent")
        self.assertEqual(len(self.qb.added), 1)

    def test_overlap_denied_quality_and_existing_task(self):
        self.sub(4, "1080p")
        self.site.release(1, "1-4")
        self.site.release(2, "4-5")
        self.site.release(3, 6, quality="720p")
        self.site.release(4, 7)["download_allowed"] = False
        self.site.release(5, 8)
        self.qb.items[sample_torrent(5)[1]] = {"save_path": "/previous"}
        self.scan()
        self.assertEqual(self.site.issued, [2])
        history = {h["state"]: h for h in self.db.dashboard()["history"]}
        self.assertEqual(history["existing"]["actual_path"], "/previous")
        self.assertEqual(history["sent"]["label"], "4–5")

    def test_detail_fallback_pause_and_resubscription(self):
        sub = self.sub(1)
        self.db.write("UPDATE subscriptions SET resolution_mode='legacy' WHERE id=?", (sub,))
        version = self.site.release(2, 2)
        del version["release_scope"], version["info_hash"]
        self.db.write("UPDATE subscriptions SET active=0 WHERE id=?", (sub,))
        self.scan()
        self.assertFalse(self.qb.added)
        self.db.write("UPDATE subscriptions SET active=1 WHERE id=?", (sub,))
        self.scan()
        self.db.write("UPDATE subscriptions SET active=0,removed=1 WHERE id=?", (sub,))
        self.sub(1)
        self.scan()
        self.assertEqual(len(self.qb.added), 1)

    def test_search_choose_and_duplicate(self):
        app = Application(self.db, "test", lambda _: self.site, lambda _: self.qb)
        app.action("/api/settings", {"api_key": "example-key", "qb_url": "http://qb:8080", "qb_user": "u",
                                    "qb_pass": "example-password", "interval": 15, "save_path": PATH})
        visible = str(app.dashboard())
        self.assertNotIn("example-key", visible)
        self.assertNotIn("example-password", visible)
        found = app.action("/api/search", {"query": "测试剧"})
        self.assertEqual(found["items"][0]["id"], WORK["media_id"])
        data = {"media_id": WORK["media_id"], "season": 1, "start": 3, "resolutions": [], "save_path": PATH}
        app.action("/api/subscribe", data)
        with self.assertRaises(Problem):
            app.action("/api/subscribe", data)


class FormatTests(unittest.TestCase):
    def test_download_status_uses_progress_and_distinguishes_no_seeds(self):
        self.assertEqual(download_status({"state": "stalledDL", "progress": 0.25, "num_complete": 0})["kind"], "no_seeds")
        self.assertEqual(download_status({"state": "stalledDL", "progress": 0.25, "num_complete": 2})["kind"], "waiting")
        self.assertEqual(download_status({"state": "stalledUP", "progress": 1})["kind"], "complete")
        self.assertEqual(download_status({"state": "downloading", "progress": 0.1, "dlspeed": 15360})["speed"], 15360)
        self.assertEqual(download_status(None)["kind"], "missing")

    def test_scopes_and_legacy_titles(self):
        self.assertEqual(episode_range("1–3,E6"), {1, 2, 3, 6})
        self.assertEqual(episode_range("1-3,broken"), set())
        self.assertEqual(coverage({"release_name": "测试.第1季.第12集"}, {}, 1), {12})
        self.assertEqual(coverage({"release_name": "Test.S02E05"}, WORK, 1), set())
        self.assertEqual(coverage({"release_name": "Test.S01E01-E04"}, WORK, 1), set())
        self.assertEqual(coverage({"release_name": "Test.S01E01E02"}, WORK, 1), set())
        self.assertEqual(coverage({"release_name": "Test.S01.2160p"}, {}, 1), set())
        pack = {"release_scope": {"category": "tv", "season": "1", "scope": "complete"}}
        self.assertEqual(coverage(pack, WORK, 1), set())
        self.assertEqual(coverage(pack, {**WORK, "episode_count": 3}, 1), {1, 2, 3})

    def test_torrent_integrity(self):
        data, expected, _ = sample_torrent(1)
        verify_torrent(data, expected)
        for invalid in (data + b"junk", b"d4:info", b"<html>", sample_torrent(2)[0]):
            with self.assertRaises(Problem):
                verify_torrent(invalid, expected)

    def test_signed_url_never_receives_api_key(self):
        site = Cola("key-for-test")
        calls = []
        payloads = [b'{"download_url":"https://www.colapt.com/downloads/token/123?exp=60&sig=test"}',
                    sample_torrent(123)[0]]
        def respond(req, timeout):
            calls.append((req.get_method(), req.full_url, dict(req.header_items())))
            return io.BytesIO(payloads.pop(0))
        with patch.object(site.opener, "open", side_effect=respond):
            self.assertEqual(site.torrent(123), sample_torrent(123)[0])
        self.assertEqual(calls[0][:2], ("POST", "https://www.colapt.com/api/v1/torrents/123/download-links"))
        self.assertEqual(calls[0][2]["X-api-key"], "key-for-test")
        self.assertNotIn("X-api-key", calls[1][2])
        self.assertTrue(calls[1][1].endswith("?exp=60&sig=test"))


if __name__ == "__main__":
    unittest.main()
