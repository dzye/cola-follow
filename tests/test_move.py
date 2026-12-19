"""Subscription migration, with a controllable in-memory qB and a real SQLite store."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from app.clients import Problem, QB
from app.server import Application
from app.state import Store


OLD = "/downloads/show"
NEW = "/archive/新剧 & 旧剧/show"
ADDED = 1780000000


class Downloader:
    def __init__(self):
        self.rows = {}
        self.entries = {}
        self.calls = []
        self.fail = None
        self.lose_ack = False

    def find(self, value):
        return self.rows.get(value)

    def find_many(self, hashes=None):
        return {k: r for k, r in self.rows.items() if not hashes or k in hashes}

    def files(self, value):
        return self.entries[value]

    def set_location(self, value, target):
        self.calls.append((value, target))
        if self.fail == value:
            raise Problem("目标不可写")
        self.rows[value].update(save_path=target, content_path=target + "/" + self.entries[value][0]["name"])
        if self.lose_ack:
            raise Problem("模拟 POST 超时")


class MoveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root)
        self.store.save_config({"qb_url": "http://offline", "qb_user": "", "api_key": "offline"})
        self.qb = Downloader()
        self.app = Application(self.store, "test", qb_factory=lambda _: self.qb)
        self.media = {"title": "Show", "media_id": "series"}
        self.sid = self.store.add_sub(self.media, 1, 1, [], OLD)
        self.sub = self.store.current(self.sid)
        self.enterContext(patch("app.move.time.sleep"))
        # Run the worker synchronously except when explicitly simulating a restart.
        self.enterContext(patch("app.move.threading.Thread.start", lambda thread: thread.run()))

    def job(self, n, state="sent", sub=None):
        value = f"{n:040x}"
        name = f"Show - S01E{n:02}.mkv"
        job = self.store.reserve(sub or self.sub, {"id": n, "release_name": name}, {n}, value, str(n))
        if state != "pending":
            self.store.write("UPDATE jobs SET state=?,tried=?,actual_path=? WHERE id=?",
                             (state, ADDED if state == "sent" else 0, OLD, job["id"]))
            if state != "cleaned":
                self.qb.rows[value] = dict(hash=value, save_path=OLD, progress=1, state="stalledUP",
                                           added_on=ADDED, content_path=OLD + "/" + name)
                self.qb.entries[value] = [{"name": name, "size": 4096}]
        return value

    def action(self, action="preview", target=NEW, **kwargs):
        return self.app.action("/api/move", dict(id=self.sid, save_path=target, action=action, **kwargs))

    def start(self, target=NEW):
        plan = self.action(target=target)
        self.action("start", target, token=plan["token"])
        return plan

    def status(self):
        return self.store.dashboard()["subscriptions"][0].get("move")

    def test_all_history_pending_paused_and_unrelated(self):
        history = [self.job(n) for n in range(1, 53)]
        pending = self.job(53, "pending")
        external = self.job(54, "existing")
        cleaned = self.job(55, "cleaned")
        other = self.store.add_sub(self.media, 2, 1, [], OLD)
        other_hash = self.job(60, sub=self.store.current(other))
        self.app.action("/api/subscription", {"id": self.sid, "action": "pause"})
        plan = self.start()
        self.assertEqual([plan[k] for k in ("total", "pending", "external", "skipped")], [52, 1, 1, 1])
        self.assertEqual(self.qb.calls, [(h, NEW) for h in history])
        jobs = {j["hash"]: j for j in self.store.rows("SELECT * FROM jobs")}
        for h in history:
            self.assertEqual((jobs[h]["save_path"], jobs[h]["actual_path"]), (NEW, NEW))
        for h in (external, cleaned, other_hash):
            self.assertEqual(jobs[h]["save_path"], OLD)
        self.assertEqual((jobs[pending]["save_path"], jobs[pending]["actual_path"]), (NEW, ""))
        self.assertEqual(self.store.covered(self.sub), set(range(1, 56)))
        self.assertEqual(self.store.current(self.sid), {**self.sub, "active": 0, "save_path": NEW})

    def test_recreated_season_cannot_move_previous_subscription(self):
        old = self.job(1)
        self.app.action("/api/subscription", {"id": self.sid, "action": "remove"})
        self.sid = self.store.add_sub(self.media, 1, 2, [], OLD)
        self.sub = self.store.current(self.sid)
        self.job(2, "pending")
        self.assertEqual(self.start()["total"], 0)
        self.assertFalse(self.qb.calls)
        self.assertEqual(self.qb.rows[old]["save_path"], OLD)
        self.assertEqual(self.store.current(self.sid)["save_path"], NEW)
        self.assertIsNone(self.store.reserve(self.sub, {"id": 3, "release_name": "E3"}, {3}, "a" * 40, "3"))

    def test_preview_is_read_only_and_confirmation_binds_jobs_and_path(self):
        self.job(1)
        plan = self.action()
        for args in ({}, {"token": "invalid"}, {"token": plan["token"], "target": "/another"}):
            with self.assertRaises(Problem):
                self.action("start", **args)
        self.job(2)
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", token=plan["token"])
        self.assertFalse(self.qb.calls)
        self.assertFalse(self.status())

    def test_path_and_task_validation(self):
        h = self.job(1)
        self.job(2)
        for path in (None, False, 3, "/", "../show", "/bad/../show", "/bad\\name", OLD + "/"):
            with self.subTest(path=path), self.assertRaises(Problem):
                self.action(target=path)
        for fields in (dict(state="missingFiles"), dict(state="moving"), dict(state="checkingUP"),
                       dict(auto_tmm=True), dict(added_on=ADDED + 121), dict(save_path="/other")):
            with patch.dict(self.qb.rows[h], fields), self.assertRaises(Problem):
                self.action()
        self.qb.rows.pop(h)
        with self.assertRaisesRegex(Problem, "找不到"):
            self.action()
        self.assertFalse(self.qb.calls)

    def test_shared_source_nested_target_and_filesystem_conflicts(self):
        h = self.job(1)
        name = self.qb.entries[h][0]["name"]
        self.qb.entries[h].append({"name": "subs/ep1.ass", "size": 32})
        other = "f" * 40
        for directory, file in (("/downloads", "show/" + name), (NEW, "subs/EP1.ass")):
            self.qb.rows[other] = dict(hash=other, save_path=directory)
            self.qb.entries[other] = [{"name": file}]
            with self.assertRaisesRegex(Problem, "共用"):
                self.action()
        del self.qb.rows[other]
        with patch.dict(os.environ, COLA_BROWSE_QB_ROOT=NEW, COLA_BROWSE_ROOT=str(self.root)):
            (self.root / "subs").mkdir()
            (self.root / "subs" / "EP1.ass.!qB").touch()
            with self.assertRaisesRegex(Problem, "同名"):
                self.action()
        self.assertFalse(self.qb.calls)

    def test_reservation_change_and_cleanup_are_blocked_during_move(self):
        self.job(1)
        self.app.tracker.scanning.add(self.sid)
        with self.assertRaisesRegex(Problem, "正在检查"):
            self.action()
        self.app.tracker.scanning.clear()
        with patch("app.move.threading.Thread.start"):
            self.start()
        self.assertEqual(self.status()["state"], "moving")
        for route, action in (("subscription", "remove"), ("subscription", "pause"), ("cleanup", "delete"),
                              ("move", "retry"), ("move", "preview")):
            with self.assertRaises(Problem) as failure:
                self.app.action("/api/" + route, {"id": self.sid, "action": action})
            self.assertEqual(failure.exception.status, 409)
        self.assertIsNone(self.store.reserve(self.sub, {"id": 2}, {2}, "a" * 40, "2"))
        with patch.object(self.app.tracker, "_scan") as scan:
            self.app.tracker.scan(self.sub, None, self.qb)
            scan.assert_not_called()
        self.app = Application(Store(self.root), "test", qb_factory=lambda _: self.qb)
        self.assertEqual(self.status()["state"], "failed")
        self.action("retry")
        self.assertEqual(self.store.current(self.sid)["save_path"], NEW)
        self.assertFalse(self.status())

    def test_partial_failure_retries_only_remaining_tasks(self):
        first, second = self.job(1), self.job(2)
        self.qb.fail = second
        self.start()
        self.assertEqual(self.status()["done"], 1)
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.qb.fail = None
        self.action("retry")
        self.assertEqual(self.qb.calls, [(first, NEW), (second, NEW), (second, NEW)])
        self.assertEqual(self.store.current(self.sid)["save_path"], NEW)

    def test_failed_move_can_return_to_original(self):
        first = self.job(1)
        self.qb.fail = self.job(2)
        self.start()
        self.start(OLD)
        self.assertEqual(self.qb.calls[-1], (first, OLD))
        self.assertFalse(self.status())
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)

    def test_failed_move_can_be_closed_offline_without_deleting_or_restarting_tasks(self):
        h = self.job(1)
        self.qb.fail = self.job(2)
        self.start()
        del self.qb.rows[self.qb.fail]
        with self.assertRaises(Problem):
            self.action("retry")
        with self.assertRaises(Problem):
            self.action("abandon", "/stale")
        with patch.object(self.qb, "find_many", side_effect=AssertionError):
            self.action("abandon")
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(h, NEW), (self.qb.fail, NEW)])
        self.assertEqual(self.store.current(self.sid)["active"], 0)
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 0}])
        self.assertEqual([j["actual_path"] for j in self.store.rows("SELECT * FROM jobs ORDER BY id")], [NEW, OLD])

    def test_new_shared_file_appearing_mid_batch_stops_next_move(self):
        first, second = self.job(1), self.job(2)
        move = self.qb.set_location
        def add_sibling(value, path):
            move(value, path)
            other = "f" * 40
            self.qb.rows[other] = dict(hash=other, save_path=OLD)
            self.qb.entries[other] = self.qb.entries[second]
        with patch.object(self.qb, "set_location", side_effect=add_sibling):
            self.start()
        self.assertEqual(self.qb.calls, [(first, NEW)])
        self.assertIn("共用", self.status()["message"])

    def test_seeding_stop_and_partial_progress_loss_are_not_success(self):
        h = self.job(1)
        with patch("app.move.time.sleep", side_effect=lambda _: self.qb.rows[h].update(state="stoppedUP")):
            self.start()
        self.assertIn("做种已停止", self.status()["message"])
        self.qb.rows[h].update(state="stalledUP")
        self.action("retry")
        self.assertFalse(self.status())
        self.qb.rows[h].update(state="stoppedDL", progress=0.5)
        with patch("app.move.time.sleep", side_effect=lambda _: self.qb.rows[h].update(progress=0)):
            self.start(OLD)
        self.assertIn("进度降低", self.status()["message"])

    def test_lost_ack_is_reconciled_without_repeating_post(self):
        h = self.job(1)
        self.qb.lose_ack = True
        self.start()
        self.assertEqual(self.status()["state"], "failed")
        self.action("retry")
        self.assertEqual(self.qb.calls, [(h, NEW)])
        self.assertFalse(self.status())

    def test_qb_reporting_success_without_target_file_is_not_enough(self):
        self.job(1)
        self.qb.directory_entries = lambda _: []
        self.start()
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.assertIn("目标目录确认", self.status()["message"])
        with self.assertRaisesRegex(Problem, "目标已变化"):
            self.action("retry", "/stale")

    def test_false_success_and_late_recheck_do_not_commit(self):
        h = self.job(1)
        def corrupt(*args):
            self.qb.rows[h].update(state="downloading", progress=0)
        with patch("app.move.time.sleep", side_effect=corrupt):
            self.start()
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        with self.assertRaisesRegex(Problem, "下载完成"):
            self.action("retry")

    def test_cleaning_replacement_and_wrong_tag_are_not_moved(self):
        self.job(1)
        self.store.write("UPDATE jobs SET replacement_json='{}'")
        with self.assertRaisesRegex(Problem, "换源"):
            self.action()
        self.store.write("UPDATE jobs SET replacement_json='',state='cleaning'")
        with self.assertRaisesRegex(Problem, "清理"):
            self.action()
        self.store.write("UPDATE jobs SET state='sent'")
        self.store.write("UPDATE cleanup_files SET owner_tag='cola-abc',registered_hash=(SELECT hash FROM jobs)")
        with self.assertRaisesRegex(Problem, "归属"):
            self.action()
        self.assertFalse(self.qb.calls)

    def test_set_location_sends_only_one_valid_hash_and_exact_destination(self):
        client = QB({"qb_url": "http://localhost", "qb_user": "", "qb_pass": ""})
        client.logged_in = True
        with patch.object(client, "call", return_value=b"") as request:
            for value in ("all", "", "a" * 40 + "|" + "b" * 40, "broken"):
                with self.assertRaises(Problem):
                    client.set_location(value, NEW)
            client.set_location("c" * 40, NEW)
            request.assert_called_once()
            endpoint, body, kind = request.call_args.args
            self.assertEqual(endpoint, "torrents/setLocation")
            self.assertEqual(parse_qs(body.decode()), {"hashes": ["c" * 40], "location": [NEW]})
            self.assertEqual(kind, "application/x-www-form-urlencoded")
