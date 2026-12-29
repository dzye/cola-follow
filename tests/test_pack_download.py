"""Tracker → SQLite → qB selective downloads with real, in-memory v1 torrents."""
import hashlib
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.episodes import episode_range
from app.state import Store
from app.tracker import Tracker

if __package__:
    from .test_tracker import PATH, WORK, ReplacementDownloader, Site, bencode
else:
    from test_tracker import PATH, WORK, ReplacementDownloader, Site, bencode


class PackSite(Site):
    def __init__(self):
        super().__init__()
        self.packs, self.files = {}, {}

    def pack(self, rid, episodes, *, unknown=None, **kwargs):
        release = self.release(rid, episodes, **kwargs)
        names = ["cover.jpg"] + ["Video/unknown.mkv" if n == unknown else f"Video/Test.S01E{n:02d}.mkv"
                                 for n in sorted(episode_range(episodes))] + ["Test.S01E01.ass"]
        length = 16384
        contents = [(name.encode() * length)[:length] for name in names]
        info = {b"name": f"Test.S01.{rid}".encode(), b"piece length": length, b"private": 1,
                b"pieces": b"".join(hashlib.sha1(data).digest() for data in contents),
                b"files": [{b"path": name.encode().split(b"/"), b"length": length} for name in names]}
        value = hashlib.sha1(bencode(info)).hexdigest()
        self.packs[rid] = bencode({b"info": info})
        self.details[rid]["info_hash"] = release["info_hash"] = value
        # Deliberately return a different order than the torrent to exercise index mapping.
        self.files[value] = [{"index": i, "name": name, "size": length, "priority": 1, "progress": 0}
                             for i, name in reversed(list(enumerate(names)))]
        return value

    def torrent(self, rid):
        if rid not in self.packs:
            return super().torrent(rid)
        self.issued.append(rid)
        return self.packs[rid]


class SelectiveDownloader(ReplacementDownloader):
    base, user = "http://qb.invalid", "test"

    def __init__(self, site):
        super().__init__()
        self.site = site
        self.starts = []

    def add(self, data, path, stopped=False, tag=None):
        super().add(data, path, stopped=stopped, tag=tag)
        value = self.added[-1][0]
        if value in self.site.files:
            self.file_lists[value] = [dict(f) for f in self.site.files[value]]
            self.items[value].update(state="stoppedDL" if stopped else "downloading",
                                     tags=tag or "", added_on=int(time.time()), auto_tmm=False)
            self.events[-1] = ("add_stopped" if stopped else "add", value)

    def set_file_priority(self, value, indexes, priority):
        self.events.append(("priority", value, self.items[value]["state"], set(indexes), priority))
        for row in self.file_lists[value]:
            if row["index"] in indexes:
                row["priority"] = priority

    def start(self, value):
        self.starts.append((value, {f["name"] for f in self.files(value) if f["priority"]}))
        super().start(value)


class PackDownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.site = PackSite()
        self.qb = SelectiveDownloader(self.site)
        for context in (patch.dict(os.environ, {"COLA_MEDIA_ROOT": "", "COLA_QB_ROOT": ""}),
                        patch("app.pack_download.time.sleep")):
            context.start()
            self.addCleanup(context.stop)
        self.restart()

    def restart(self):
        self.db = Store(self.directory)
        self.tracker = Tracker(self.db, lambda _: self.site, lambda _: self.qb)

    def scan(self):
        self.tracker.cycle({"api_key": "test"})

    def jobs(self):
        return self.db.rows("SELECT j.*,e.n FROM jobs j JOIN episodes e ON e.job_id=j.id ORDER BY e.n")

    def assert_jobs(self, expected, state="sent"):
        rows = self.jobs()
        self.assertEqual([(r["n"], r["torrent_id"], r["state"]) for r in rows],
                         [(n, rid, state) for n, rid in expected], self.db.rows("SELECT note FROM subscriptions"))
        self.assertEqual(len(rows), self.db.rows("SELECT COUNT(*) AS n FROM jobs")[0]["n"])
        if state == "sent":
            self.assertEqual(self.db.rows("SELECT * FROM pack_pending"), [])

    def test_pending_single_checks_external_pack_before_retry_to_future_path(self):
        from app.move import Moves

        sid = self.db.add_sub(WORK, 1, 4, [], PATH)
        self.site.release(10, 4)
        with patch.object(self.site, "torrent", side_effect=Problem("timeout", "colapt_network")):
            self.scan()
        self.assert_jobs([(4, 10)], "pending")
        pack = self.site.pack(11, "1-4")
        self.qb.items[pack] = dict(hash=pack, progress=1, state="stalledUP", save_path="/other")
        self.qb.file_lists[pack] = [dict(f, progress=1) for f in self.site.files[pack]]
        moves = Moves(self.tracker)
        opts = dict(id=sid, save_path="/future", future_only=True)
        plan = moves.action(dict(opts, action="preview"))
        moves.action(dict(opts, action="start", token=plan["token"]))
        self.scan()
        self.assertEqual(self.site.issued, [])
        self.assertEqual(self.qb.added, [])
        self.assert_jobs([(4, 10)], "pending")
        # An unchecked file in an external pack must not mask a real gap.
        for f in self.qb.file_lists[pack]:
            if "E04.mkv" in f["name"]:
                f.update(priority=0, progress=0)
        self.scan()
        self.assertEqual(self.site.issued, [10])
        self.assertEqual(self.qb.added[0][1], "/future")
        self.assert_jobs([(4, 10)])

    def test_single_and_pack_only_fill_missing_episodes_at_or_after_start(self):
        self.db.add_sub(WORK, 1, 3, [], PATH)
        value = self.site.pack(10, "1-5")
        self.site.release(11, 4)
        self.scan()
        self.assert_jobs([(3, 10), (4, 11), (5, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E03.mkv", "测试剧 - S01E05.mkv"})])
        self.assertEqual([e for e in self.qb.events if e[1] == value],
                         [("add_stopped", value), ("priority", value, "stoppedDL", {0, 1, 2, 4, 6}, 0),
                          ("rename", value), ("rename", value), ("start", value)])
        tag = self.qb.items[value]["tags"]
        self.assertTrue(tag.startswith("cola-"))
        for row in self.jobs()[::2]:
            entry = json.loads(row["pack_json"])
            self.assertEqual((entry["index"], entry["episode"]), (row["n"], row["n"]))
            self.assertIn("proof", entry)
            self.assertEqual(row["actual_path"], PATH + "/" + tag)
        self.assertEqual(len(self.db.rows("SELECT * FROM cleanup_files WHERE owner_tag=?", (tag,))), 2)

    def test_latest_rolling_packs_cover_only_new_numbers_after_restart(self):
        sid = self.db.add_sub(WORK, 1, None, [], PATH, start_mode="latest")
        first = self.site.pack(10, "1-3")
        self.scan()
        self.assertEqual(self.db.current(sid)["start_ep"], 3)
        self.assert_jobs([(3, 10)])
        self.restart()
        second = self.site.pack(11, "1-5", later=True)
        self.scan()
        third = self.site.pack(12, "4-6", later=True)
        self.scan()
        self.restart()
        self.scan()
        self.assert_jobs([(3, 10), (4, 11), (5, 11), (6, 12)])
        self.assertEqual(self.site.issued, [10, 11, 12])
        self.assertEqual(len({path for _, path in self.qb.added}), 3)
        self.assertEqual(self.qb.starts, [(first, {"测试剧 - S01E03.mkv"}),
                                          (second, {"测试剧 - S01E04.mkv", "测试剧 - S01E05.mkv"}),
                                          (third, {"测试剧 - S01E06.mkv"})])

    def test_prior_pack_and_overlapping_versions_choose_only_four_once(self):
        self.db.add_sub(WORK, 1, 1, [], PATH)
        first = self.site.pack(10, "E01-E03")
        self.scan()
        self.site.release(11, 2)
        self.site.release(12, 3)
        second = self.site.pack(13, "E01-E04", seeders=12)
        self.site.pack(14, "E01-E04", seeders=2)
        self.scan()
        self.restart()
        self.scan()
        self.assert_jobs([(1, 10), (2, 10), (3, 10), (4, 13)])
        self.assertEqual(self.qb.starts, [(first, {f"测试剧 - S01E0{i}.mkv" for i in (1, 2, 3)}),
                                         (second, {"测试剧 - S01E04.mkv"})])
        self.assertEqual(self.site.issued, [10, 13])

    def test_disjoint_pack_reports_gap_and_later_fills_middle(self):
        sid = self.db.add_sub(WORK, 1, 1, [], PATH)
        self.site.pack(10, "1,3")
        self.scan()
        self.assert_jobs([(1, 10), (3, 10)])
        self.assertIn("第 2 集未提交", self.db.current(sid)["note"])
        self.restart()
        second = self.site.pack(11, "1-4")
        self.scan()
        self.assert_jobs([(1, 10), (2, 11), (3, 10), (4, 11)])
        self.assertEqual(self.qb.starts[-1], (second, {"测试剧 - S01E02.mkv", "测试剧 - S01E04.mkv"}))
        self.assertNotIn("未提交", self.db.current(sid)["note"])

    def test_mislabeled_single_never_starts_an_entire_pack(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        disguised = self.site.pack(10, "1-2")
        self.site.groups[0]["versions"][0]["release_scope"]["episodes"] = "2"
        self.site.release(11, 2)
        self.scan()
        self.assert_jobs([(2, 11)])
        self.assertNotIn(disguised, self.qb.items)
        self.assertEqual(len(self.qb.added), 1)

    def test_unrecognized_higher_quality_pack_falls_back_before_lock(self):
        sid = self.db.add_sub(WORK, 1, 2, [], PATH)
        bad = self.site.pack(10, "1-3", unknown=2, quality="2160p")
        self.site.release(11, 2, quality="1080p")
        self.scan()
        self.assert_jobs([(2, 11)])
        self.assertEqual(self.site.issued, [10, 11])
        self.assertNotIn(bad, self.qb.items)
        self.assertEqual(self.db.current(sid)["locked_resolution"], "1080p")

    def test_partial_external_task_is_untouched_and_only_missing_episodes_queued(self):
        self.db.add_sub(WORK, 1, 1, [], PATH)
        external = self.site.pack(10, "1-4")
        other = self.site.pack(11, "1-4")
        self.qb.items[external] = {"save_path": "/previous", "state": "pausedDL", "hash": external}
        self.qb.file_lists[external] = [dict(f, priority=int(f["index"] == 1), progress=int(f["index"] == 3))
                                        for f in self.site.files[external]]
        snapshot = self.qb.files(external)
        self.scan()
        self.restart()
        self.scan()
        self.assert_jobs([(2, 11), (4, 11)])
        self.assertEqual(self.qb.files(external), snapshot)
        self.assertFalse(any(event[1] == external for event in self.qb.events))
        self.assertEqual(self.qb.starts, [(other, {"测试剧 - S01E02.mkv", "测试剧 - S01E04.mkv"})])

    def test_start_ack_without_state_change_is_pending_and_retried(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-2")
        with patch.object(self.qb, "start") as ignored:
            self.scan()
            ignored.assert_called_once_with(value)
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(self.db.rows("SELECT armed FROM pack_pending"), [{"armed": 1}])
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E02.mkv"})])
        self.assertEqual(len(self.qb.added), 1)

    def test_removed_source_before_add_does_not_block_alternative_after_restart(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        self.site.pack(10, "1-2")
        with patch.object(self.qb, "add", side_effect=Problem("模拟提交前断线")):
            self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.db.write("UPDATE jobs SET tried=tried-180")
        self.restart()
        self.site.release(11, 2)
        original = self.site.torrent

        def issue(rid):
            if rid == 10:
                raise Problem("站点已移除该版本", "gone")
            return original(rid)

        with patch.object(self.site, "torrent", side_effect=issue):
            self.scan()
        self.assert_jobs([(2, 11)])
        self.assertEqual(len(self.qb.added), 1)

    def test_removed_subscription_without_add_does_not_block_later_start(self):
        sid = self.db.add_sub(WORK, 1, 1, [], PATH)
        value = self.site.pack(10, "1-3")
        with patch("app.pack_download.deliver", return_value=False):
            self.scan()
        self.assert_jobs([(1, 10), (2, 10), (3, 10)], "pending")
        self.db.write("UPDATE subscriptions SET removed=1,active=0 WHERE id=?", (sid,))
        self.db.add_sub(WORK, 1, 3, [], PATH)
        self.restart()
        self.scan()
        self.assert_jobs([(3, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E03.mkv"})])

    def test_removed_subscription_with_pending_add_does_not_restart_old_task(self):
        sid = self.db.add_sub(WORK, 1, 1, [], PATH)
        value = self.site.pack(10, "1-3")
        with patch.object(self.qb, "set_file_priority", side_effect=Problem("模拟设置失败")):
            self.scan()
        self.db.write("UPDATE subscriptions SET removed=1,active=0 WHERE id=?", (sid,))
        new = self.db.add_sub(WORK, 1, 3, [], PATH)
        self.restart()
        self.scan()
        self.assertEqual(self.qb.items[value]["state"], "stoppedDL")
        self.assertIn("旧订阅中第 3 集", self.db.current(new)["note"])
        self.assertEqual(self.qb.events, [("add_stopped", value)])

    def test_lost_start_response_recovers_without_restarting_or_readding(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-3")
        start = self.qb.start

        def lost_response(task):
            start(task)
            raise Problem("模拟启动后断线", "network_transient")

        with patch.object(self.qb, "start", side_effect=lost_response):
            self.scan()
        self.site.groups.clear()
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10), (3, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E02.mkv", "测试剧 - S01E03.mkv"})])
        self.assertEqual((len(self.qb.added), self.site.issued), (1, [10]))

    def test_readded_pack_with_same_tags_after_lost_start_is_not_claimed(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-3")
        with patch.object(self.qb, "start", side_effect=Problem("模拟启动中断")):
            self.scan()
        task = self.qb.items[value]
        for item in self.jobs():
            owner = json.loads(item["speed_json"])["owner"]
            self.assertEqual((owner["hash"], owner["tag"], owner["added"]), (value, task["tags"], task["added_on"]))
        task["added_on"] += 1
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10), (3, 10)], "pending")
        self.assertEqual(self.qb.starts, [])
        self.assertEqual(len(self.qb.added), 1)

    def test_unrecognizable_file_list_after_start_stops_only_the_owned_task(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-2")
        start = self.qb.start

        def changed_list(task):
            start(task)
            self.qb.file_lists[task][0]["name"] = "unexpected-file.mkv"

        with patch.object(self.qb, "start", side_effect=changed_list):
            self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(self.qb.items[value]["state"], "stoppedDL")
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(len(self.qb.starts), 1)

    def test_missing_tag_on_retry_does_not_modify_task(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-2")
        with patch.object(self.qb, "set_file_priority", side_effect=Problem("模拟设置失败")):
            self.scan()
        self.qb.items[value]["tags"] = "changed"
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(self.qb.events, [("add_stopped", value)])

    def test_lost_priority_response_is_rechecked_before_start(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-2")
        priority = self.qb.set_file_priority

        def lost_response(*args):
            priority(*args)
            raise Problem("模拟设置文件优先级后断线", "network_transient")

        with patch.object(self.qb, "set_file_priority", side_effect=lost_response):
            self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(self.qb.items[value]["state"], "stoppedDL")
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E02.mkv"})])
        self.assertEqual([event[0] for event in self.qb.events], ["add_stopped", "priority", "rename", "start"])

    def test_priority_failure_stays_stopped_until_subscription_resumes(self):
        sid = self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-3")
        with patch.object(self.qb, "set_file_priority", side_effect=Problem("模拟设置失败")):
            self.scan()
        self.assert_jobs([(2, 10), (3, 10)], "pending")
        self.assertEqual(self.db.rows("SELECT armed FROM pack_pending"), [{"armed": 0}])
        self.db.write("UPDATE subscriptions SET active=0 WHERE id=?", (sid,))
        self.restart()
        self.scan()
        self.assertEqual(self.qb.items[value]["state"], "stoppedDL")
        self.assertEqual(self.qb.events, [("add_stopped", value)])
        self.db.write("UPDATE subscriptions SET active=1 WHERE id=?", (sid,))
        self.scan()
        self.assert_jobs([(2, 10), (3, 10)])
        self.assertEqual(self.qb.starts, [(value, {"测试剧 - S01E02.mkv", "测试剧 - S01E03.mkv"})])
        self.assertEqual(len(self.qb.added), 1)

    def test_partial_rename_resumes_by_index_and_preserves_source_names(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-3")
        rename = self.qb.rename_file

        def interrupted(key, old, new):
            self.assertEqual(self.qb.items[key]["state"], "stoppedDL")
            rename(key, old, new)
            raise Problem("模拟改名后断线")

        with patch.object(self.qb, "rename_file", side_effect=interrupted):
            self.scan()
        self.assert_jobs([(2, 10), (3, 10)], "pending")
        self.assertFalse(self.qb.starts)
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10), (3, 10)])
        self.assertEqual(len(self.qb.added), 1)
        self.assertEqual(self.qb.events.count(("rename", value)), 2)
        for job in self.jobs():
            pack = json.loads(job["pack_json"])
            self.assertEqual(pack["original"], f'Video/Test.S01E{job["n"]:02}.mkv')
            self.assertEqual(pack["name"], f'测试剧 - S01E{job["n"]:02}.mkv')
            self.assertEqual(self.db.rows("SELECT source_name FROM cleanup_files WHERE job_id=?", (job["id"],)),
                             [{"source_name": pack["name"]}])
        self.assertTrue(all(f["priority"] == 0 for f in self.qb.files(value) if f["index"] not in (2, 3)))

    def test_rename_conflict_stays_stopped_and_does_not_overwrite(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-2")
        with patch.object(self.qb, "directory_entries", create=True, return_value=["测试剧 - S01E02.MKV"]):
            self.scan()
        self.assert_jobs([(2, 10)], "pending")
        self.assertEqual(self.qb.items[value]["state"], "stoppedDL")
        self.assertNotIn(("rename", value), self.qb.events)
        self.assertIn("同名", self.jobs()[0]["selection_note"])

    def test_rename_retry_rejects_swapped_equal_size_indices(self):
        self.db.add_sub(WORK, 1, 2, [], PATH)
        value = self.site.pack(10, "1-3")
        with patch.object(self.qb, "rename_file", side_effect=Problem("模拟断线")):
            self.scan()
        a, b = [f for f in self.qb.file_lists[value] if f["index"] in (2, 3)]
        a["index"], b["index"] = b["index"], a["index"]
        self.restart()
        self.scan()
        self.assert_jobs([(2, 10), (3, 10)], "pending")
        self.assertFalse(self.qb.starts)
        self.assertNotIn(("rename", value), self.qb.events)

    def test_season_two_matches_single_episode_naming(self):
        from app.pack_download import _layout
        names = [f"[示例剧].Example.2026.S02E{n:02d}.1080p.WEB-DL.H265-GROUP.mkv"
                 for n in range(1, 9)]
        entries = [dict(name=name, size=500, episode=n) for n, name in enumerate(names, 1)]
        files = [dict(name=name, size=500, index=i) for i, name in enumerate(names)]
        plan = _layout(entries, files, {8}, {"title": "示例剧", "season": 2})
        self.assertEqual([e["name"] for e in plan], names[:7] + ["示例剧 - S02E08.mkv"])
        self.assertEqual(plan[7]["original"], names[7])
