import hashlib
import io
import json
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
from app.tracker import Tracker, download_status, related_work, related_work_match


WORK = {"media_id": "rc-demo", "title": "测试剧", "year": 2026, "original_title": "Test Series",
        "category": "tv", "episode_count": None, "series": {"season_number": 1}, "douban_id": "987"}
PATH = "/downloads/电视剧/测试剧"


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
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
    base, user = 'http://qb:8080', 'u'

    def __init__(self):
        self.items, self.added, self.lose_ack = {}, [], False

    def login(self):
        pass

    def find(self, info_hash):
        return self.items.get(info_hash)

    def add(self, data, path, stopped=False, tag=None):
        hash_value = hashlib.sha1(data[7:-1]).hexdigest()
        self.items[hash_value] = {"hash": hash_value, "save_path": path, "tags": tag, "added_on": int(time.time())}
        self.added.append((hash_value, path))
        if self.lose_ack:
            raise Problem("模拟提交后断线")


class ReplacementDownloader(Downloader):
    def __init__(self):
        super().__init__()
        self.file_lists, self.retained, self.events = {}, [], []
        self.lose_remove_ack = False

    def add(self, data, path, stopped=False, tag=None):
        super().add(data, path, stopped=stopped, tag=tag)
        value = hashlib.sha1(data[7:-1]).hexdigest()
        self.items[value].update({"state": "downloading", "progress": 0, "dlspeed": 1,
                                  "num_complete": 1, "num_seeds": 1, "last_activity": time.time()})
        self.file_lists[value] = [{"name": f"old-{value[:6]}.mkv"}]
        if stopped:
            self.items[value]["state"] = "stoppedDL"
        self.events.append(("add_stopped" if stopped else "add", value))

    def find_many(self, hashes=None):
        return {h: item for h, item in self.items.items() if not hashes or h in hashes}

    def files(self, value):
        return [dict(row) for row in self.file_lists[value]]

    def stop(self, value):
        self.events.append(("stop", value))
        self.items[value]["state"] = "stoppedDL"

    def start(self, value):
        self.events.append(("start", value))
        self.items[value]["state"] = "downloading"

    def rename_file(self, value, old, new):
        self.events.append(("rename", value))
        next(row for row in self.file_lists[value] if row["name"] == old)["name"] = new

    def remove_without_files(self, value):
        self.events.append(("remove_keep_files", value))
        self.retained.extend(row["name"] for row in self.file_lists.pop(value))
        self.items.pop(value)
        if self.lose_remove_ack:
            self.lose_remove_ack = False
            raise Problem("模拟移除后断线", "network_transient")

    def standardize_video(self, value, title, season, label, *, verify=None):
        self.events.append(("standardize", value))
        return ""

    def download_limit(self):
        return 0


class LaggedReplacementDownloader(ReplacementDownloader):
    """Model qB accepting a command before its task list reflects the change."""
    def __init__(self):
        super().__init__()
        self.stale = {}

    def find(self, value):
        if self.stale.get(value):
            return self.stale[value].pop(0)
        return super().find(value)

    def stop(self, value):
        old = dict(self.items[value])
        super().stop(value)
        self.stale[value] = [old, old]

    def remove_without_files(self, value):
        old = dict(self.items[value])
        super().remove_without_files(value)
        self.stale[value] = [old, old]

    def add(self, data, path, stopped=False, tag=None):
        super().add(data, path, stopped=stopped, tag=tag)
        if stopped:
            value = hashlib.sha1(data[7:-1]).hexdigest()
            self.stale[value] = [None, None]

    def start(self, value):
        old = dict(self.items[value])
        super().start(value)
        self.stale[value] = [old, old]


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
        self.site.release(8, 6, media={**WORK, "media_id": "same-name", "douban_id": "different-subject"}, later=True)
        self.scan()
        self.make_tracker()
        self.scan()
        self.assertEqual(self.site.issued, [5])
        self.assertEqual(self.qb.added, [(sample_torrent(5)[1], PATH)])

    def test_latest_includes_current_episode_once_then_follows_next(self):
        self.site.release(1, 11)
        self.site.release(2, 12)
        self.site.release(3, 12, seeders=5)
        self.site.release(4, 20, season=2)
        sub = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 12)
        self.assertEqual(self.site.issued, [3])
        self.site.release(5, 12, later=True, seeders=9)
        self.site.release(6, 13, later=True)
        self.make_tracker()
        self.scan()
        self.scan()
        self.assertEqual(self.site.issued, [3, 6])
        self.assertEqual(self.db.current(sub)["start_ep"], 12)

    def test_latest_baseline_survives_incomplete_scan_and_new_release(self):
        for n in (1, 2, 3):
            self.site.release(n, n)
        sub = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.site.broken_page = 2
        self.scan()
        self.assertIsNone(self.db.current(sub)["start_ep"])
        self.assertEqual(self.site.issued, [])
        self.site.broken_page = 0
        self.site.release(4, 4, later=True)
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 3)
        self.assertEqual(self.site.issued, [3, 4])

    def test_latest_waits_for_seeded_episode_without_backfilling_pack(self):
        self.site.release(1, 11)
        self.site.release(2, "1-12")
        latest = self.site.release(3, 12, seeders=0)
        sub = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 12)
        self.assertEqual(self.site.issued, [])
        latest["seeders"] = 1
        self.scan()
        self.assertEqual(self.site.issued, [3])

    def test_latest_before_premiere_starts_at_one(self):
        sub = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 1)
        self.assertEqual(self.site.issued, [])
        self.site.release(1, 1, later=True)
        self.scan()
        self.assertEqual(self.site.issued, [1])

    def test_latest_can_start_from_related_catalog_single(self):
        anchor = {**WORK, "directors": [{"id": 12}], "actors": [{"name": "李帝勋"}, {"name": "金惠秀"}]}
        alias = {**anchor, "media_id": "other-catalog-id"}
        self.site.release(1, 11, media=anchor)
        self.site.release(2, 12, media=alias)
        self.site.release(3, "12-13", media=alias)
        sub = self.db.add_sub(anchor, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 12)
        self.assertEqual(self.site.issued, [2])

    def test_latest_resubscription_locks_quality_on_next_uncovered_episode(self):
        self.site.release(1, 12)
        previous = self.sub(12)
        self.scan()
        self.db.write("UPDATE subscriptions SET active=0,removed=1 WHERE id=?", (previous,))
        sub = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.db.current(sub)["start_ep"], 12)
        self.assertIn("等待第 13 集", self.db.current(sub)["note"])
        self.site.release(2, 13, later=True, quality="2160p")
        self.scan()
        self.assertEqual(self.db.current(sub)["locked_resolution"], "2160p")
        self.assertEqual(self.site.issued, [1, 2])

    def test_new_start_mode_does_not_retry_earlier_pending_episodes(self):
        self.site.release(1, 1)
        self.site.release(2, 12)
        previous = self.sub(1)
        with patch.object(self.site, "torrent", side_effect=Problem("连接超时", "colapt_network")):
            self.scan()
        self.assertEqual(len(self.db.dashboard()["history"]), 2)
        self.db.write("UPDATE subscriptions SET active=0,removed=1 WHERE id=?", (previous,))
        future = self.sub()
        self.scan()
        self.scan()
        self.assertEqual(self.db.current(future)["start_ep"], 13)
        self.assertEqual(self.site.issued, [])
        self.db.write("UPDATE subscriptions SET active=0,removed=1 WHERE id=?", (future,))
        self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        self.scan()
        self.assertEqual(self.site.issued, [2])
        self.assertEqual(self.db.rows("SELECT label FROM jobs WHERE state='pending'"), [{"label": "1"}])

    def test_explicit_start_already_covered_does_not_block_new_episodes(self):
        self.site.release(1, 12)
        previous = self.sub(12)
        self.scan()
        self.db.write("UPDATE subscriptions SET active=0,removed=1 WHERE id=?", (previous,))
        new = self.sub(12)
        self.site.release(2, 13)
        self.scan()
        self.assertEqual(self.db.current(new)["start_ep"], 12)
        self.assertEqual(self.site.issued, [1, 2])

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
        self.sub(4, ["1080p"])
        self.site.release(1, "1-4")
        self.site.release(2, "4-5")
        self.site.release(3, 6, quality="720p")
        self.site.release(4, 7)["download_allowed"] = False
        self.site.release(5, 8)
        self.qb.items[sample_torrent(5)[1]] = {"save_path": "/previous"}
        # This downloader cannot select pack files. Only independent singles are safe.
        self.site.release(6, 4)
        self.site.release(7, 5)
        self.scan()
        self.assertEqual(self.site.issued, [6, 7])
        history = {h["label"]: h for h in self.db.dashboard()["history"]}
        self.assertEqual({n: h["state"] for n, h in history.items()}, {"4": "sent", "5": "sent", "8": "existing"})
        self.assertEqual(history["8"]["actual_path"], "/previous")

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

    def test_web_start_modes_and_older_requests(self):
        app = Application(self.db, "test", lambda _: self.site, lambda _: self.qb)
        self.db.save_config({"api_key": "test"})
        app.action("/api/search", {"query": WORK["title"]})
        data = {"media_id": WORK["media_id"], "season": 1, "resolutions": [], "save_path": PATH}
        for mode, start in (("from", None), ("from", 0), ("future", 1), ("latest", 1),
                            ("legacy", None), ("unexpected", None), (None, None)):
            with self.subTest(mode=mode, start=start), self.assertRaises(Problem):
                app.action("/api/subscribe", {**data, "mode": mode, "start": start})
        self.assertFalse(app.tracker.wake.is_set())
        self.assertEqual(self.db.dashboard()["subscriptions"], [])
        for options, expected in (({}, ("future", None)), ({"start": None}, ("future", None)),
                                  ({"start": "8"}, ("from", 8)), ({"mode": "future"}, ("future", None)),
                                  ({"mode": "latest", "start": None}, ("latest", None)),
                                  ({"mode": "from", "start": "8"}, ("from", 8))):
            with self.subTest(options=options):
                app.action("/api/subscribe", {**data, **options})
                sub, = Store(self.db.root).dashboard()["subscriptions"]
                self.assertEqual((sub["start_mode"], sub["start_ep"]), expected)
                app.action("/api/subscription", {"action": "remove", "id": sub["id"]})

    def test_zero_or_unknown_seeders_wait_and_seeded_release_is_chosen(self):
        self.sub(1)
        self.site.release(1, 1, seeders=0)
        self.site.release(2, 1, seeders=None)
        self.scan()
        self.assertEqual(self.qb.added, [])
        self.assertIn("暂无有做种", self.db.current(1)["note"])
        self.site.release(3, 1, seeders=2)
        self.scan()
        self.assertEqual(self.qb.added, [(sample_torrent(3)[1], PATH)])

    def test_prefers_same_seeded_release_group_and_falls_back_once(self):
        self.sub(1)
        first = self.site.release(1, 1, seeders=2)
        first.update(release_name="Test.S01E01.1080p-GROUPA", release_group="GROUPA")
        second = self.site.release(2, 2, seeders=5)
        second.update(release_name="Test.S01E02.1080p-GROUPA", release_group="GROUPA")
        other = self.site.release(3, 2, seeders=9)
        other.update(release_name="Test.S01E02.1080p-GROUPB", release_group="GROUPB")
        fallback = self.site.release(4, 3, seeders=3)
        fallback.update(release_name="Test.S01E03.1080p-GROUPB", release_group="GROUPB")
        self.scan()
        self.assertEqual(self.site.issued, [1, 2, 4])
        self.assertEqual(self.db.current(1)["preferred_group"], "GROUPA")
        self.assertEqual(len(self.db.covered(self.db.current(1))), 3)

    def test_chooses_much_better_seeded_release_over_preferred_group(self):
        self.sub(1)
        self.site.release(1, 1, seeders=2).update(release_name="Test.S01E01.1080p-GROUPA", release_group="GROUPA")
        self.site.release(2, 2, seeders=1).update(release_name="Test.S01E02.1080p-GROUPA", release_group="GROUPA")
        self.site.release(3, 2, seeders=9).update(release_name="Test.S01E02.1080p-GROUPB", release_group="GROUPB")
        self.scan()
        self.assertEqual(self.site.issued, [1, 3])
        self.assertEqual(self.db.current(1)["preferred_group"], "GROUPA")

    def stalled_task(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        self.site.release(1, 1)
        self.scan()
        self.site.release(2, 1)
        self.qb.events.clear()
        return self.stall(1)

    def stall(self, rid):
        value = sample_torrent(rid)[1]
        self.qb.items[value].update(state="stalledDL", progress=0.2, dlspeed=0,
                                    num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        return value

    def test_readded_or_unidentified_task_never_stopped_or_renamed(self):
        h = self.stalled_task()
        current = dict(self.qb.items[h])
        for changed in (dict(hash="e"*40), dict(tags=""), dict(added_on=None), dict(auto_tmm=True),
                        dict(added_on=current["added_on"]+1), dict(save_path="/manual")):
            with self.subTest(changed=changed):
                self.qb.items[h] = {**current, **changed}
                self.scan()
                self.assertEqual(self.qb.events, [])
                job, = self.db.dashboard()["history"]
                self.assertIn("归属", job["selection_note"])
                self.assertFalse(job["replacement_json"])
        self.qb.items[h] = current
        with patch.object(self.qb, "base", "http://different"):
            self.scan()
        self.db.write("UPDATE jobs SET name_checked=0")
        current.update(state="stalledUP", progress=1, tags="manual")
        self.scan()
        self.assertEqual(self.qb.events, [])
        self.assertEqual(self.site.issued, [1])

    def test_resumed_replacement_checks_task_before_renaming_or_removing(self):
        h = self.stalled_task()
        with patch.object(self.qb, "rename_file", side_effect=Problem("断线", "network_transient")):
            self.scan()
        job, = self.db.dashboard()["history"]
        self.assertEqual(json.loads(job["replacement_json"])["phase"], "backing_up")
        self.qb.items[h]["tags"] = ""
        self.make_tracker()
        self.scan()
        self.assertEqual(self.qb.events, [("stop", h)])
        self.assertFalse(self.db.dashboard()["history"][0]["replacement_json"])

    def test_ownership_changed_after_stop_or_rename_never_mutates_new_task(self):
        h = self.stalled_task()
        stop, rename = self.qb.stop, self.qb.rename_file
        original = dict(self.qb.items[h])

        def changed_after(fn):
            def replace(*args):
                fn(*args)
                self.qb.items[h]["tags"] = "manual"
            return replace

        with patch.object(self.qb, "stop", side_effect=changed_after(stop)):
            self.scan()
        self.assertEqual(self.qb.events, [("stop", h)])
        self.qb.items[h] = original
        self.qb.events.clear()
        with patch.object(self.qb, "rename_file", side_effect=changed_after(rename)):
            self.scan()
        self.assertEqual(self.qb.events, [("stop", h), ("rename", h)])
        self.assertFalse(self.db.dashboard()["history"][0]["replacement_json"])

    def test_interrupted_replacement_waits_for_original_downloader(self):
        h = self.stalled_task()
        self.qb.lose_remove_ack = True
        self.scan()
        self.assertNotIn(h, self.qb.items)
        self.qb.events.clear()
        self.make_tracker()
        with patch.object(self.qb, "base", "http://different"):
            self.scan()
        self.assertEqual(self.qb.events, [])
        job, = self.db.dashboard()["history"]
        self.assertTrue(job["replacement_json"])
        self.assertIn("切回原下载器", job["selection_note"])
        self.scan()
        self.assertEqual(set(self.qb.items), {sample_torrent(2)[1]})

    def test_manual_alternative_added_between_removal_and_submission_is_not_started(self):
        self.stalled_task()
        target = sample_torrent(2)[1]
        self.qb.lose_remove_ack = True
        self.scan()
        self.qb.items[target] = dict(hash=target, save_path="/manual", state="stoppedDL", progress=0)
        self.qb.events.clear()
        self.make_tracker()
        self.scan()
        self.assertEqual(self.qb.events, [])
        self.assertEqual(self.db.dashboard()["history"][0]["state"], "existing")

    def test_shared_nested_paths_checked_before_stop_and_rechecked_afterwards(self):
        h = self.stalled_task()
        other = "f"*40
        filename = self.qb.files(h)[0]["name"]
        self.qb.items[other] = dict(hash=other, save_path="/downloads")
        self.qb.file_lists[other] = [{"name": "电视剧/测试剧/" + filename}]
        self.scan()
        self.assertEqual(self.qb.events, [])
        self.assertFalse(self.db.dashboard()["history"][0]["replacement_json"])
        self.qb.items[other]["save_path"] = "/other"
        self.qb.items[other]["download_path"] = "/tmp/incomplete"
        self.qb.items[h]["download_path"] = "/tmp/incomplete/电视剧/测试剧"
        self.scan()
        self.assertEqual(self.qb.events, [])
        stop = self.qb.stop
        self.qb.items[other].pop("download_path")

        def simultaneous_change(value):
            stop(value)
            self.qb.items[other]["save_path"] = "/downloads"

        with patch.object(self.qb, "stop", side_effect=simultaneous_change):
            self.scan()
        self.assertEqual(self.qb.events, [("stop", h), ("start", h)])
        self.assertFalse(self.db.dashboard()["history"][0]["replacement_json"])

    def test_no_seed_cooldown_tried_hashes_and_shared_switch_budget_survive_restart(self):
        self.stalled_task()
        now = time.time()
        with patch("app.tracker.time.time", return_value=now):
            self.scan()
        self.stall(2)
        self.site.release(3, 1, seeders=1)
        self.make_tracker()
        with patch("app.tracker.time.time", return_value=now + 21599):
            self.scan()
        self.assertEqual(self.site.issued, [1, 2])
        with patch("app.tracker.time.time", return_value=now + 21600):
            self.scan()
        self.assertEqual(self.site.issued, [1, 2, 3])
        self.assertEqual(len(self.qb.retained), 2)
        h = self.stall(3)
        self.site.release(4, 1, seeders=20)
        self.make_tracker()
        with patch("app.tracker.time.time", return_value=now + 43201):
            self.scan()
            self.qb.items[h].update(state="downloading", dlspeed=128, completed=100, dl_limit=-1)
            self.scan()
        with patch("app.tracker.time.time", return_value=now + 45002):
            self.scan()
        self.assertEqual(self.site.issued, [1, 2, 3])
        self.assertEqual(len(self.qb.retained), 2)
        self.assertIn("上限", self.db.dashboard()["history"][0]["selection_note"])

    def test_legacy_unmarked_task_protected_and_legacy_switches_count(self):
        h = self.stalled_task()
        self.qb.items[h]["tags"] = ""
        self.db.write("UPDATE jobs SET speed_json=''")
        self.scan()
        self.assertIn("历史任务", self.db.dashboard()["history"][0]["selection_note"])
        self.assertEqual(self.qb.events, [])
        from app.cleanup import identity
        tag = "cola-" + "1"*32
        self.qb.items[h]["tags"] = tag
        self.db.write("UPDATE cleanup_files SET owner_tag=?,registered_hash=?,downloader=?",
                      (tag, h, identity(self.qb)))
        legacy = dict(tried=["e"*40, h])
        self.db.write("UPDATE jobs SET speed_json=?", (json.dumps(legacy),))
        self.scan()
        self.assertEqual(self.qb.events, [])
        with patch("app.tracker.time.time", return_value=time.time() + 22000):
            self.scan()
        self.assertEqual(self.site.issued, [1, 2])
        health = json.loads(self.db.rows("SELECT speed_json FROM jobs")[0]["speed_json"])
        self.assertEqual(health["switches"], 2)
        self.assertEqual(self.qb.items[sample_torrent(2)[1]]["state"], "downloading")

    def test_stalled_task_is_replaced_without_running_duplicate_or_deleting_files(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1, seeders=2)
        old.update(release_name="Test.S01E01.1080p-GROUPA", release_group="GROUPA")
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.qb.items[old_hash].update(state="stalledDL", progress=0.35, dlspeed=0,
                                       num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        replacement = self.site.release(2, 1, seeders=2)
        replacement.update(release_name="Test.S01E01.1080p-GROUPB", release_group="GROUPB")
        self.qb.events.clear()
        self.scan()
        new_hash = sample_torrent(2)[1]
        self.assertEqual(set(self.qb.items), {new_hash})
        self.assertEqual([item[0] for item in self.qb.events],
                         ["stop", "rename", "remove_keep_files", "add_stopped", "standardize", "start"])
        self.assertEqual(self.qb.items[new_hash]["state"], "downloading")
        self.assertTrue(self.qb.retained[0].startswith(".cola-incomplete-"))
        self.assertEqual(len(self.db.dashboard()["history"]), 1)
        self.assertEqual(self.db.covered(self.db.current(1)), {1})

    def test_delisted_manual_pack_prevents_replacement_of_overlapping_single(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        original = sample_torrent(1)[1]
        self.qb.items[original].update(state="stalledDL", progress=0.1, dlspeed=0,
                                       num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, seeders=3)
        self.db.write("INSERT INTO manual_episodes(media_id,season,n,hash) VALUES(?,1,1,?)",
                      (WORK["media_id"], "a" * 40))
        self.qb.events.clear()
        self.scan()
        self.assertEqual(self.qb.events, [])
        self.assertEqual(set(self.qb.items), {original})
        self.assertEqual(self.site.issued, [1])

    def test_lost_remove_ack_resumes_without_adding_a_duplicate(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.qb.items[old_hash].update(state="stalledDL", progress=0.1, dlspeed=0,
                                       num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, seeders=3)
        self.qb.lose_remove_ack = True
        self.scan()
        self.assertEqual(self.qb.items, {})
        self.assertTrue(self.db.dashboard()["history"][0]["replacement_json"])
        self.make_tracker()
        self.scan()
        self.assertEqual(set(self.qb.items), {sample_torrent(2)[1]})
        self.assertEqual(len(self.db.dashboard()["history"]), 1)

    def test_reselection_waits_for_asynchronous_qb_confirmations(self):
        self.qb = LaggedReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.qb.items[old_hash].update(state="stalledDL", progress=0, dlspeed=0,
                                       num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, seeders=2)
        with patch("app.tracker.time.sleep"):
            self.scan()
        new_hash = sample_torrent(2)[1]
        self.assertEqual(set(self.qb.items), {new_hash})
        self.assertEqual(self.qb.items[new_hash]["state"], "downloading")
        self.assertEqual(self.db.dashboard()["history"][0]["state"], "sent")

    def test_sustained_slow_download_switches_to_better_seeded_single_episode(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        self.site.release(1, 1, seeders=1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.qb.items[old_hash].update(state="downloading", progress=0.10, completed=100_000_000,
                                       dlspeed=1024, dl_limit=-1, num_complete=1, num_seeds=1)
        self.site.release(2, 1, seeders=5)
        start = time.time()
        with patch("app.tracker.time.time", return_value=start):
            self.scan()
        self.assertIn(old_hash, self.qb.items)
        self.qb.items[old_hash]["completed"] += 1_000_000
        with patch("app.tracker.time.time", return_value=start + 1801):
            self.scan()
        new_hash = sample_torrent(2)[1]
        self.assertEqual(set(self.qb.items), {new_hash})
        self.assertEqual(self.qb.items[new_hash]["state"], "downloading")
        history = self.db.dashboard()["history"]
        self.assertEqual(len(history), 1)
        self.assertIn("实际速度仍需观察", history[0]["selection_note"])
        self.assertTrue(self.qb.retained[0].startswith(".cola-incomplete-"))
        health = json.loads(self.db.rows("SELECT speed_json FROM jobs")[0]["speed_json"])
        self.assertEqual(health["slow_switches"], 1)
        self.assertIn(old_hash, health["tried"])
        self.site.release(3, 1, seeders=15)
        self.qb.items[new_hash].update(progress=0.1, completed=50_000_000, dl_limit=-1, dlspeed=1024)
        with patch("app.tracker.time.time", return_value=start + 1900):
            self.scan()
        with patch("app.tracker.time.time", return_value=start + 3701):
            self.scan()
        self.assertEqual(set(self.qb.items), {new_hash})  # Six-hour cooldown prevents cycling.

    def test_slow_download_keeps_current_if_no_better_seeded_single(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        self.site.release(1, 1, seeders=1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.qb.items[old_hash].update(state="downloading", progress=0.1, completed=100_000_000,
                                       dlspeed=1024, dl_limit=-1, num_complete=1, num_seeds=1)
        self.site.release(2, 1, seeders=1)
        self.site.release(3, "1-2", seeders=20)
        start = time.time()
        with patch("app.tracker.time.time", return_value=start):
            self.scan()
        with patch("app.tracker.time.time", return_value=start + 1801):
            self.scan()
        self.assertEqual(set(self.qb.items), {old_hash})
        self.assertIn("暂无做种明显更多", self.db.dashboard()["history"][0]["selection_note"])

    def test_speed_limit_or_mostly_finished_task_does_not_trigger_slow_swap(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        self.site.release(1, 1, seeders=1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        self.site.release(2, 1, seeders=10)
        current = self.qb.items[old_hash]
        current.update(state="downloading", progress=0.1, completed=100_000_000,
                       dlspeed=1024, dl_limit=-1, num_complete=1, num_seeds=1)
        start = time.time()
        with patch("app.tracker.time.time", return_value=start):
            self.scan()
        with patch.object(self.qb, "download_limit", return_value=1024), \
             patch("app.tracker.time.time", return_value=start + 1801):
            self.scan()
        current["progress"] = 0.8
        with patch("app.tracker.time.time", return_value=start + 3602):
            self.scan()
        self.assertEqual(set(self.qb.items), {old_hash})
        self.assertNotIn("remove_keep_files", [event[0] for event in self.qb.events])

    def test_manual_stop_and_recovered_speed_cancel_planned_swap(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        sub_id = self.sub(1)
        self.site.release(1, 1, seeders=1)
        self.scan()
        old_hash = sample_torrent(1)[1]
        candidate = self.site.release(2, 1, seeders=5)
        sub = self.db.current(sub_id)
        current = self.qb.items[old_hash]
        current.update(state="downloading", progress=0.1, completed=100, dl_limit=-1, dlspeed=100_000)
        job = self.db.rows("SELECT * FROM jobs WHERE id=1")[0]
        self.assertTrue(self.tracker.plan_replacement(job, candidate, self.site, self.qb, "slow"))
        self.tracker.continue_replacement(job, sub, self.qb)
        self.assertEqual(set(self.qb.items), {old_hash})
        self.assertEqual(self.db.rows("SELECT replacement_json FROM jobs")[0]["replacement_json"], "")
        current.update(state="stalledDL", dlspeed=0, num_complete=0, num_seeds=0)
        job = self.db.rows("SELECT * FROM jobs WHERE id=1")[0]
        self.assertTrue(self.tracker.plan_replacement(job, candidate, self.site, self.qb))
        current["state"] = "stoppedDL"  # The user stopped it before our stop request.
        self.tracker.continue_replacement(job, sub, self.qb)
        self.assertEqual(set(self.qb.items), {old_hash})
        self.assertEqual(current["state"], "stoppedDL")
        self.assertNotIn("remove_keep_files", [event[0] for event in self.qb.events])

    def test_failed_alternative_verification_never_stops_the_original(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        h = sample_torrent(1)[1]
        self.qb.items[h].update(state="stalledDL", progress=0.2, dlspeed=0,
                                num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, seeders=2)
        self.qb.events.clear()
        with patch.object(self.site, "torrent", side_effect=Problem("模拟网络故障", "colapt_network")):
            self.scan()
        self.assertEqual(set(self.qb.items), {h})
        self.assertNotIn("stop", [event[0] for event in self.qb.events])

    def test_shared_file_never_gets_removed_during_reselection(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        h = sample_torrent(1)[1]
        self.qb.items[h].update(state="stalledDL", progress=0.2, dlspeed=0,
                                num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, seeders=2)
        self.qb.items["f"*40] = {"hash": "f"*40, "save_path": PATH, "state": "stoppedDL", "progress": 0}
        self.qb.file_lists["f"*40] = [dict(self.qb.file_lists[h][0])]
        self.qb.events.clear()
        self.scan()
        self.assertEqual(set(self.qb.items), {h, "f"*40})
        self.assertEqual(self.qb.events, [])
        self.assertFalse(self.db.dashboard()["history"][0]["replacement_json"])
        self.assertIn("其他任务共用", self.db.dashboard()["history"][0]["selection_note"])

    def test_completed_and_recently_stalled_tasks_are_not_replaced(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        h = sample_torrent(1)[1]
        old["seeders"] = 0
        self.site.release(2, 1, seeders=2)
        self.qb.items[h].update(state="stalledDL", progress=0, dlspeed=0,
                                num_complete=0, num_seeds=0, last_activity=time.time()-10)
        self.scan()
        self.assertEqual(set(self.qb.items), {h})
        self.qb.items[h].update(state="stalledUP", progress=1, last_activity=time.time()-3600)
        self.scan()
        self.assertEqual(set(self.qb.items), {h})

    def test_other_existing_pack_blocks_reselection(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        sub = self.sub(1)
        old = self.site.release(1, 1)
        self.scan()
        h = sample_torrent(1)[1]
        self.qb.items[h].update(state="stalledDL", progress=0, dlspeed=0,
                                num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, "1-2", seeders=0)
        self.site.release(3, 1, seeders=2)
        pack_hash = sample_torrent(2)[1]
        self.qb.items[pack_hash] = {"hash": pack_hash, "save_path": PATH, "state": "stalledDL", "progress": 0}
        self.qb.file_lists[pack_hash] = [{"name": "other-pack/E01.mkv"}]
        self.scan()
        self.assertEqual(set(self.qb.items), {h, pack_hash})
        self.assertIn("避免重复", self.db.dashboard()["history"][0]["selection_note"])

    def test_other_existing_pack_blocks_new_single_episode_download(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        sub = self.sub(1)
        pack = self.site.release(1, "1-2", seeders=0, quality="720p")
        self.site.release(2, 1, seeders=2, quality="1080p")
        self.db.write("UPDATE subscriptions SET resolution='1080p' WHERE id=?", (sub,))
        h = sample_torrent(pack["id"])[1]
        self.qb.items[h] = {"hash": h, "save_path": PATH, "state": "stalledDL", "progress": 0}
        self.qb.file_lists[h] = [{"name": "pack/E01.mkv"}]
        self.scan()
        self.assertEqual(set(self.qb.items), {h})
        self.assertEqual(self.db.dashboard()["history"], [])
        self.assertIn("避免重复", self.db.current(sub)["note"])

    def test_related_catalog_single_can_replace_without_crossing_unrelated_title(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        people = {"directors": [{"id": 12}], "actors": [{"name": "李帝勋 Lee"}, {"name": "金惠秀"}]}
        anchor = {**WORK, **people}
        alias = {**anchor, "media_id": "other-catalog-id", "year": 2016}
        self.db.add_sub(anchor, 1, 1, "1080p", PATH)
        old = self.site.release(1, 1, media=anchor)
        self.scan()
        h = sample_torrent(1)[1]
        self.qb.items[h].update(state="stalledDL", progress=0, dlspeed=0,
                                num_complete=0, num_seeds=0, last_activity=time.time()-3600)
        old["seeders"] = 0
        self.site.release(2, 1, media=alias, seeders=2)
        self.scan()
        self.assertEqual(set(self.qb.items), {sample_torrent(2)[1]})

    def test_related_catalog_uses_stable_identifier_before_people_metadata(self):
        self.qb = ReplacementDownloader()
        self.make_tracker()
        anchor = {"media_id": "old-catalog", "title": "雪中悍刀行", "year": 2026,
                  "category": "anime", "episode_count": None, "douban_id": "subject-123",
                  "series": {"season_number": 1}, "directors": [], "actors": []}
        alias = {**anchor, "media_id": "new-catalog"}
        sub = self.db.add_sub(anchor, 1, 1, "1080p", PATH)
        self.site.release(1, 1, media=anchor)
        self.scan()
        self.site.release(2, 2, media=alias, later=True)
        self.scan()
        self.assertEqual(self.site.issued, [1, 2])
        self.assertEqual(self.db.current(sub)["note"].split(" · ")[0], "已确认 1 个下载任务")

    def test_related_catalog_enriches_summary_before_submission(self):
        self.make_tracker()
        anchor = {"media_id": "old-catalog", "title": "雪中悍刀行", "year": 2026,
                  "category": "anime", "episode_count": None, "douban_id": "subject-123",
                  "series": {"season_number": 1}}
        alias = {**anchor, "media_id": "new-catalog"}
        sub = self.db.add_sub(anchor, 1, 1, "1080p", PATH)
        self.site.release(1, 1, media=anchor)
        self.scan()
        version = self.site.release(2, 2, media=alias, later=True)
        for key in ("media_id", "info_hash", "download_allowed", "status", "publication_stage", "published_at"):
            version.pop(key)
        self.scan()
        self.assertEqual(self.site.issued, [1, 2])
        self.assertEqual(self.db.current(sub)["note"].split(" · ")[0], "已确认 1 个下载任务")

    def test_related_catalog_enriches_missing_scope_before_season_filter(self):
        self.make_tracker()
        anchor = {"media_id": "old-catalog", "title": "雪中悍刀行", "year": 2026,
                  "category": "anime", "episode_count": None, "douban_id": "subject-123",
                  "series": {"season_number": 1}}
        alias = {**anchor, "media_id": "new-catalog"}
        sub = self.db.add_sub(anchor, 1, 1, "1080p", PATH)
        self.site.release(1, 1, media=anchor)
        self.scan()
        version = self.site.release(2, 2, media=alias, later=True)
        version.pop("release_scope")
        self.scan()
        self.assertEqual(self.site.issued, [1, 2])
        self.assertEqual(self.db.current(sub)["note"].split(" · ")[0], "已确认 1 个下载任务")

    def test_related_catalog_rejects_conflicting_stable_identifier(self):
        anchor = {"title": "雪中悍刀行", "category": "anime", "douban_id": "subject-123",
                  "actors": [{"name": "甲"}, {"name": "乙"}], "directors": [{"id": 1}]}
        other = {**anchor, "douban_id": "subject-456"}
        self.assertEqual(related_work_match(anchor, other), (False, "稳定标识不一致：douban_id"))


class FormatTests(unittest.TestCase):
    def test_file_operations_take_precedence_over_download_progress(self):
        for state in ("moving", "checkingDL", "checkingUP", "checkingResumeData"):
            for progress in (0.45, 1):
                with self.subTest(state=state, progress=progress):
                    status = download_status({"state": state, "progress": progress})
                    self.assertEqual(status["kind"], "moving" if state == "moving" else "checking")

    def test_download_status_uses_progress_and_distinguishes_no_seeds(self):
        self.assertEqual(download_status({"state": "stalledDL", "progress": 0.25, "num_complete": 0})["kind"], "no_seeds")
        self.assertEqual(download_status({"state": "stalledDL", "progress": 0.25, "num_complete": 2})["kind"], "waiting")
        self.assertEqual(download_status({"state": "stalledUP", "progress": 1})["kind"], "complete")
        self.assertEqual(download_status({"state": "downloading", "progress": 0.1, "dlspeed": 15360})["speed"], 15360)
        self.assertEqual(download_status(None)["kind"], "missing")

    def test_related_catalog_entries_need_matching_title_director_and_cast(self):
        anchor = {"title": "第二个信号", "category": "tv", "directors": [{"id": 1}],
                  "actors": [{"name": "李帝勋 Lee"}, {"name": "金惠秀"}, {"name": "赵震雄"}]}
        related = {"title": "第二个信号", "category": "tv", "directors": [{"id": 1}],
                   "actors": [{"name": "李帝勋"}, {"name": "金惠秀"}]}
        self.assertTrue(related_work(anchor, related))
        self.assertFalse(related_work(anchor, {**related, "directors": [{"id": 2}]}))
        self.assertFalse(related_work(anchor, {**related, "actors": [{"name": "李帝勋"}]}))

    def test_related_catalog_match_reports_stable_identifier_reason(self):
        anchor = {"title": "第二个信号", "category": "tv", "douban_id": "subject-123"}
        related = {"title": "第二个信号", "category": "tv", "douban_id": "subject-123"}
        self.assertEqual(related_work_match(anchor, related), (True, "稳定标识一致：douban_id"))

    def test_related_catalog_alias_can_use_title_category_and_year(self):
        anchor = {"title": "雪中悍刀行", "category": "anime", "year": 2026}
        related = {"title": "雪中悍刀行", "category": "anime", "year": 2026}
        self.assertEqual(related_work_match(anchor, related), (True, "片名、分类、年份一致"))
        self.assertFalse(related_work(anchor, {**related, "year": 2025}))

    def test_related_catalog_allows_tv_anime_reclassification_only_same_year(self):
        anchor = {"title": "雪中悍刀行", "category": "tv", "year": 2026}
        related = {"title": "雪中悍刀行", "category": "anime", "year": 2026}
        self.assertEqual(related_work_match(anchor, related),
                         (True, "片名、tv/anime分类兼容、年份一致"))
        self.assertFalse(related_work(anchor, {**related, "year": 2021}))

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
