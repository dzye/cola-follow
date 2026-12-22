"""Subscription migration, with a controllable in-memory qB and a real SQLite store."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from app import pack_download
from app.cleanup import fingerprint
from app.clients import Problem, QB
from app.server import Application
from app.state import Store


OLD = "/downloads/show"
NEW = "/archive/新剧 & 旧剧/show"
ADDED = 1780000000


class Downloader:
    base, user = "http://offline", ""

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
        content = target if len(self.entries[value]) > 1 else target + "/" + self.entries[value][0]["name"]
        self.rows[value].update(save_path=target, content_path=content)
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

    def pack(self, wanted=(2, 3), pending=False, mapped=True):
        self.enterContext(patch.dict(os.environ, COLA_QB_ROOT="/downloads" if mapped else "",
                                     COLA_MEDIA_ROOT=str(self.root) if mapped else ""))
        value = "b" * 40
        entries = [dict(name=f"Show.S01E{n:02}.mkv", size=4096, episode=n, proof={"digest": "fixture"})
                   for n in (1, 2, 3)]
        pack_download.reserve(self.store, self.sub, {"id": 42, "release_name": "Show.S01E01-03"},
                              value, entries, set(wanted), self.qb)
        tag = self.store.rows("SELECT tag FROM pack_pending WHERE hash=?", (value,))[0]["tag"]
        if pending:
            return value, tag
        with self.store.db() as db:
            for job in db.execute("SELECT id,pack_json FROM jobs WHERE hash=?", (value,)):
                meta = json.loads(job["pack_json"])
                meta["index"] = meta["episode"] - 1
                db.execute("UPDATE jobs SET state='sent',tried=?,actual_path=save_path,pack_json=? WHERE id=?",
                           (ADDED, json.dumps(meta), job["id"]))
            db.execute("UPDATE cleanup_files SET snapshot='{}' WHERE owner_tag=?", (tag,))
            db.execute("DELETE FROM pack_pending WHERE hash=?", (value,))
        path = OLD + "/" + tag
        self.qb.rows[value] = dict(hash=value, save_path=path, progress=1, state="stalledUP",
                                   added_on=ADDED, content_path=path, tags=tag)
        self.qb.entries[value] = [dict(name=f["name"], size=f["size"], index=i,
                                       priority=int(i + 1 in wanted), progress=int(i + 1 in wanted))
                                  for i, f in enumerate(entries)]
        return value, tag

    def assert_pack_paths(self, root, tag, wanted=(2, 3)):
        jobs = self.store.rows("""SELECT j.*,c.snapshot FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                                 WHERE c.owner_tag=? ORDER BY j.id""", (tag,))
        self.assertEqual([int(j["label"]) for j in jobs], list(wanted))
        for j in jobs:
            path = root + "/" + tag
            self.assertEqual((j["save_path"], j["actual_path"]), (path, path))
            meta = json.loads(j["pack_json"])
            self.assertEqual((meta["root"], meta["index"], meta["proof"]["digest"]),
                             (root, int(j["label"]) - 1, "fixture"))
            self.assertIsNone(j["snapshot"])

    def test_pack_moves_once_preserving_all_members_and_ordinary_jobs(self):
        single = self.job(1)
        value, tag = self.pack()
        pending = self.job(4, "pending")
        plan = self.start()
        self.assertEqual((plan["total"], plan["pending"]), (2, 1))
        self.assertEqual(self.qb.calls, [(single, NEW), (value, NEW + "/" + tag)])
        self.assertFalse(self.status())
        self.assert_pack_paths(NEW, tag)
        self.assertEqual(self.store.rows("SELECT save_path FROM jobs WHERE hash=?", (pending,)), [{"save_path": NEW}])

    def test_move_leaves_rejected_pack_seeding_and_keeps_replacement_isolated(self):
        value, tag = self.pack(mapped=False)
        items = self.app.action("/api/cleanup", {"action": "list", "id": self.sid})["items"]
        item = next(item for item in items if item["label"] == "2")
        self.app.action("/api/retrack", dict(id=self.sid, job_id=item["id"], version=item["cleanup"]["version"]))
        fresh = self.job(2)
        path = self.store.rows("SELECT save_path FROM jobs WHERE hash=?", (fresh,))[0]["save_path"]
        self.assertTrue(path.startswith(OLD + "/cola-retry-"))
        self.store.write("UPDATE jobs SET actual_path=save_path WHERE hash=?", (fresh,))
        self.qb.rows[fresh].update(save_path=path, content_path=path + "/Show - S01E02.mkv")
        self.start()
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(fresh, NEW + "/" + Path(path).name)])
        self.assertEqual(self.qb.rows[value]["save_path"], OLD + "/" + tag)
        self.assertEqual(self.qb.rows[value]["state"], "stalledUP")

    def test_one_selected_file_in_active_pack_keeps_isolated_directory(self):
        value, tag = self.pack((3,))
        self.qb.rows[value].update(state="downloading", progress=.3)
        self.qb.entries[value][-1]["progress"] = .3
        self.start()
        self.assertFalse(self.status())
        self.assert_pack_paths(NEW, tag, (3,))

    def test_unmapped_pack_moves_only_with_original_submission_identity(self):
        value, tag = self.pack(mapped=False)
        proof = dict(hash=value, tag=tag, added=ADDED, downloader=fingerprint(["http://offline", ""]))
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"owner": proof}),))
        with patch.dict(self.qb.rows[value], added_on=ADDED + 1), self.assertRaisesRegex(Problem, "归属"):
            self.action()
        config = self.store.config()
        self.store.save_config({**config, "qb_url": "http://different"})
        with self.assertRaisesRegex(Problem, "归属"):
            self.action()
        self.store.save_config(config)
        self.store.write("UPDATE jobs SET speed_json='' WHERE label='3'")
        with self.assertRaisesRegex(Problem, "不一致"):
            self.action()
        self.assertFalse(self.qb.calls)
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"owner": proof}),))
        self.start()
        self.assertFalse(self.status())
        self.assert_pack_paths(NEW, tag)
        self.assertEqual(self.qb.calls, [(value, NEW + "/" + tag)])
        self.assertEqual(self.store.rows("SELECT DISTINCT included,downloader FROM cleanup_files"),
                         [{"included": 0, "downloader": ""}])

    def test_unconfirmed_pack_blocks_even_pending_only_move(self):
        self.pack(pending=True)
        with self.assertRaisesRegex(Problem, "尚未确认"):
            self.action()
        self.assertFalse(self.qb.calls)
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)

    def test_detached_pack_cannot_move_even_if_qb_task_is_readded(self):
        self.pack()
        self.store.write("UPDATE cleanup_files SET snapshot=?", (json.dumps({"detached": True}),))
        self.store.write("UPDATE jobs SET state='cleaned' WHERE label='2'")
        self.store.write("UPDATE cleanup_files SET deleted=1 WHERE job_id=(SELECT id FROM jobs WHERE label='2')")
        with self.assertRaisesRegex(Problem, "脱离"):
            self.action()
        self.assertFalse(self.qb.calls)

    def test_pack_validates_selection_ownership_and_exclusive_directory(self):
        value, tag = self.pack()
        for change in (dict(index=10), dict(name="wrong.mkv"), dict(size=7), dict(priority=0), dict(progress=0)):
            with self.subTest(change=change), patch.dict(self.qb.entries[value][1], change), self.assertRaises(Problem):
                self.action()
        with patch.dict(self.qb.entries[value][0], priority=1), self.assertRaises(Problem):
            self.action()
        with patch.dict(self.qb.rows[value], tags=tag + ",cola-another"), self.assertRaisesRegex(Problem, "归属"):
            self.action()
        with patch.object(self.qb, "user", "different"), self.assertRaisesRegex(Problem, "下载器"):
            self.action()
        other = self.job(4)
        with patch.dict(self.qb.rows[other], tags=tag), self.assertRaisesRegex(Problem, "标签"):
            self.action()
        with patch.dict(self.qb.entries[other][0], name=tag + "/other.mkv"), self.assertRaisesRegex(Problem, "共用"):
            self.action()
        self.qb.directory_entries = lambda path: [tag] if path == NEW else []
        with self.assertRaisesRegex(Problem, "同名"):
            self.action()
        self.assertFalse(self.qb.calls)

    def test_pack_retries_after_lost_ack_without_moving_it_again(self):
        value, tag = self.pack()
        self.qb.lose_ack = True
        self.start()
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.action("retry")
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(value, NEW + "/" + tag)])
        self.assert_pack_paths(NEW, tag)

    def test_pack_shared_by_another_subscription_is_not_moved(self):
        value, _ = self.pack()
        other = self.store.add_sub(self.media, 2, 1, [], OLD)
        self.job(4, sub=self.store.current(other))
        self.store.write("UPDATE jobs SET hash=? WHERE season=2", (value,))
        with self.assertRaisesRegex(Problem, "其他订阅共用"):
            self.action()
        self.assertFalse(self.qb.calls)

    def test_selection_changed_between_preview_and_start_blocks_the_batch(self):
        self.job(1)
        value, _ = self.pack()
        preview = self.action()
        self.qb.entries[value][1]["priority"] = 0
        with self.assertRaisesRegex(Problem, "实际选集"):
            self.action("start", token=preview["token"])
        self.assertFalse(self.qb.calls)
        self.assertFalse(self.status())

    def test_pack_can_return_to_source_after_partial_failure(self):
        value, tag = self.pack()
        self.qb.fail = self.job(4)
        self.qb.directory_entries = lambda path: [
            f["name"] for h, row in self.qb.rows.items() if row["save_path"] == path for f in self.qb.entries[h]
        ]
        self.start()
        self.assertEqual(self.status()["done"], 1)
        self.start(OLD)
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls[-1], (value, OLD + "/" + tag))
        self.assert_pack_paths(OLD, tag)

    def test_pack_abandon_updates_all_confirmed_paths(self):
        _, tag = self.pack()
        self.qb.fail = self.job(4)
        self.start()
        self.assertEqual(self.status()["done"], 1)
        self.action("abandon")
        self.assert_pack_paths(NEW, tag)
        self.assertFalse(self.store.current(self.sid)["active"])

    def test_pack_abandon_recovers_all_members_after_lost_ack(self):
        value, tag = self.pack()
        self.qb.lose_ack = True
        self.start()
        self.assertEqual(self.status()["done"], 0)
        self.action("abandon")
        self.assert_pack_paths(NEW, tag)
        self.assertEqual(self.qb.calls, [(value, NEW + "/" + tag)])
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 0}])

    def test_pack_abandon_offline_marks_actual_paths_unknown_for_all_members(self):
        value, tag = self.pack()
        self.qb.lose_ack = True
        self.start()
        with patch.object(self.qb, "find", side_effect=Problem("下载器已离线")):
            self.action("abandon")
        rows = self.store.rows("SELECT * FROM jobs WHERE hash=?", (value,))
        self.assertEqual(len(rows), 2)
        for job in rows:
            self.assertEqual(job["save_path"], OLD + "/" + tag)
            self.assertEqual(job["actual_path"], "")
            self.assertIn("未确认", job["layout_warning"])

    def test_pack_retry_preserves_seeding_and_confirmed_cleanup_choice(self):
        value, tag = self.pack()
        self.qb.lose_ack = True
        plan = self.action(retention="disable")
        self.action("start", retention="disable", token=plan["token"])
        self.qb.rows[value].update(state="stoppedUP")
        with self.assertRaisesRegex(Problem, "做种"):
            self.action("retry")
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 30}])
        self.qb.rows[value].update(state="stalledUP")
        self.action("retry")
        self.assert_pack_paths(NEW, tag)
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 0}])
        self.assertEqual(self.store.rows("SELECT DISTINCT included FROM cleanup_files"), [{"included": 0}])
        self.assertEqual(self.qb.calls, [(value, NEW + "/" + tag)])

    def start(self, target=NEW):
        plan = self.action(target=target)
        self.action("start", target, token=plan["token"])
        return plan

    def status(self):
        return self.store.dashboard()["subscriptions"][0].get("move")

    def test_future_only_offline_preserves_jobs_and_cleanup(self):
        del self.qb.rows[self.job(1)]
        self.job(2)
        self.job(3, "pending")
        self.job(4, "pending")
        self.store.write("UPDATE jobs SET tried=? WHERE label='3'", (ADDED,))
        self.store.write("UPDATE cleanup_files SET pinned=1,extend_until=?", (ADDED,))
        before = self.store.rows("SELECT * FROM cleanup_files")
        self.app.tracker.wake.clear()
        with patch.object(self.app.tracker, "qb_factory", side_effect=AssertionError("offline")):
            plan = self.action(future_only=True)
            self.assertEqual((plan["total"], plan["pending"], plan["retention"]), (0, 1, "keep"))
            self.action("start", token=plan["token"], future_only=True)
        self.assertEqual(self.store.current(self.sid)["save_path"], NEW)
        self.assertEqual([r["save_path"] for r in self.store.rows("SELECT save_path FROM jobs ORDER BY id")],
                         [OLD, OLD, OLD, NEW])
        self.assertEqual(self.store.rows("SELECT * FROM cleanup_files"), before)
        self.assertEqual(self.store.covered(self.sub), {1, 2, 3, 4})
        self.assertFalse(self.app.tracker.wake.is_set())
        self.assertFalse(self.status())

    def test_future_only_cannot_change_scope_without_confirmation(self):
        self.job(1)
        for bad in ({"skip_missing": True}, {"retention": "disable"}, {"retention": "restart"},
                    {"manual": [{}]}, {"skip_missing": "false"}):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                self.action(future_only=True, **bad)
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", token=self.action(future_only=True)["token"], retention="keep")
        self.assertEqual(self.qb.calls, [])
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.store.write("UPDATE jobs SET replacement_json='{}'")
        with self.assertRaisesRegex(Problem, "换源"):
            self.action(future_only=True)

    def test_old_files_can_follow_later_after_a_future_only_change(self):
        value, options = self.manual()
        plan = self.action(target=options["target"], future_only=True)
        self.action("start", target=options["target"], future_only=True, token=plan["token"])
        self.assertEqual(self.qb.calls, [])
        with self.assertRaisesRegex(Problem, "相同"):
            self.action(target=options["target"], future_only=True)
        self.action("start", token=self.action(**options)["token"], **options)
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(value, options["target"])])
        self.assertEqual(self.store.covered(self.sub), {1, 2})

    def test_skip_only_confirmed_missing_jobs_preserves_old_paths_and_retention(self):
        old, live = self.job(1), self.job(2)
        history = self.qb.rows.pop(old)
        with self.assertRaisesRegex(Problem, "找不到"):
            self.action()
        plan = self.action(skip_missing=True)
        self.assertEqual((plan["missing"], plan["total"]), (["1"], 1))
        with patch.dict(self.qb.rows, {old: history}), self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", skip_missing=True, token=plan["token"])
        self.action("start", skip_missing=True, token=plan["token"])
        self.assertEqual(self.qb.calls, [(live, NEW)])
        self.assertFalse(self.status())
        rows = self.store.rows("""SELECT save_path,actual_path,extend_until FROM jobs
                                JOIN cleanup_files c ON c.job_id=jobs.id ORDER BY jobs.id""")
        self.assertEqual(rows[0], dict(save_path=OLD, actual_path=OLD, extend_until=None))
        self.assertEqual(rows[1]["actual_path"], NEW)
        self.assertIsNotNone(rows[1]["extend_until"])
        self.assertEqual(self.store.covered(self.sub), {1, 2})

    def test_skip_does_not_bypass_identity_or_submission_checks(self):
        old = self.job(1)
        self.qb.rows[old]["added_on"] += 3600
        with self.assertRaisesRegex(Problem, "归属"):
            self.action(skip_missing=True)
        del self.qb.rows[old]
        self.store.write("UPDATE jobs SET state='pending'")
        with self.assertRaisesRegex(Problem, "等待提交"):
            self.action(skip_missing=True)
        self.assertFalse(self.qb.calls)

    def test_retry_cannot_change_skipped_episodes(self):
        old, live = self.job(1), self.job(2)
        history = self.qb.rows.pop(old)
        self.qb.fail = live
        self.action("start", skip_missing=True, token=self.action(skip_missing=True)["token"])
        self.assertEqual(self.status()["missing_count"], 1)
        self.qb.fail = None
        with patch.dict(self.qb.rows, {old: history}), self.assertRaisesRegex(Problem, "清单已变化"):
            self.action("retry")
        with patch.dict(self.qb.rows, {}, clear=True), self.assertRaisesRegex(Problem, "找不到"):
            self.action("retry")
        with self.assertRaises(Problem):
            self.action(future_only=True)
        self.action("retry")
        self.assertEqual(self.qb.calls, [(live, NEW), (live, NEW)])
        self.assertFalse(self.status())

    def manual(self):
        self.enterContext(patch.dict(os.environ, COLA_QB_ROOT="/downloads", COLA_MEDIA_ROOT=str(self.root)))
        media = dict(self.media, category="tv")
        self.store.write("UPDATE subscriptions SET media_json=?", (json.dumps(media),))
        value = "d" * 40
        source = "/downloads/other"
        name = "Show.S01E01-E02"
        release = dict(id=1, release_name=name, media_id=media["media_id"], info_hash=value,
                       status="approved", publication_stage="published",
                       release_scope=dict(category="tv", season="1", episodes="E01-E02"))
        self.app.tracker.site_factory = lambda _: self
        self.page = lambda *_: dict(items=[dict(media=media, versions=[release])], total_pages=1)
        self.qb.rows[value] = dict(hash=value, name=name, save_path=source, progress=1, state="stalledUP",
                                   added_on=ADDED, content_path=source, auto_tmm=False, tags="")
        self.qb.entries[value] = [dict(name=f"Show.S01E0{n}.mkv", size=5, priority=1, progress=1, index=n-1)
                                  for n in (1, 2)]
        (self.root / "other").mkdir()
        for file in self.qb.entries[value]:
            (self.root / "other" / file["name"]).write_bytes(b"video")
        post = self.qb.set_location

        def relocate(torrent, target):
            (self.root / "other").rename(self.root / "new")
            post(torrent, target)

        self.qb.set_location = relocate
        candidate, = self.action("candidates")["candidates"]
        return value, dict(target="/downloads/new", manual=[dict(hash=value, token=candidate["token"])])

    def test_manual_choice_is_opt_in_and_bound_to_inventory(self):
        value, options = self.manual()
        self.assertEqual(self.action(target=options["target"])["total"], 0)
        choice, = options["manual"]
        for forged in ([dict(choice, hash="c" * 40)], [dict(choice, token="fake")], [choice, choice]):
            with self.assertRaises(Problem):
                self.action(target=options["target"], manual=forged)
        token = self.action(**options)["token"]
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", target=options["target"], token=token)
        for obj, change in ((self.qb.rows[value], {"added_on": ADDED + 1}),
                            (self.qb.entries[value][0], {"priority": 0})):
            with patch.dict(obj, change), self.assertRaises(Problem):
                self.action("start", token=token, **options)
        self.action("candidates")
        with self.assertRaises(Problem):
            self.action("start", token=token, **options)
        self.assertFalse(self.qb.calls)
        self.assertFalse(self.store.covered(self.sub))

    def test_manual_path_checks_reject_collisions_links_and_same_size_swap(self):
        value, options = self.manual()
        token = self.action(**options)["token"]
        source = self.root / "other" / self.qb.entries[value][0]["name"]
        target = self.root / "new"
        target.mkdir()
        conflict = target / source.name
        conflict.write_bytes(b"other")
        with self.assertRaisesRegex(Problem, "同名"):
            self.action(**options)
        other = conflict.rename(self.root / "private")
        link = self.root / "hardlink"
        link.hardlink_to(source)
        with self.assertRaisesRegex(Problem, "链接"):
            self.action(**options)
        link.unlink()
        source.rename(self.root / "original")
        with self.assertRaisesRegex(Problem, "缺失"):
            self.action(**options)
        source.symlink_to(other)
        with self.assertRaisesRegex(Problem, "链接"):
            self.action(**options)
        source.unlink()
        source.write_bytes(b"video")
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", token=token, **options)
        self.assertEqual(other.read_bytes(), b"other")
        self.assertFalse(self.qb.calls)

    def test_manual_retry_after_lost_response_does_not_move_twice_or_adopt(self):
        value, options = self.manual()
        self.qb.lose_ack = True
        self.action("start", token=self.action(**options)["token"], **options)
        self.assertEqual(self.status()["manual_count"], 1)
        self.assertFalse(self.store.covered(self.sub))
        self.app = Application(Store(self.root), "test", qb_factory=lambda _: self.qb)
        self.qb.rows[value].update(state="stoppedUP")
        with self.assertRaisesRegex(Problem, "做种已停止"):
            self.action("retry", options["target"])
        self.qb.rows[value].update(state="stalledUP")
        self.action("retry", options["target"])
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(value, options["target"])])
        self.assertEqual(self.store.covered(self.sub), {1, 2})
        self.assertIsNone(self.store.reserve(self.store.current(self.sid), {"id": 7, "release_name": "E1"},
                                             {1}, "a" * 40, "1"))
        self.assertEqual(self.store.rows("SELECT * FROM jobs"), [])
        self.assertEqual(self.store.rows("SELECT * FROM cleanup_files"), [])

    def test_manual_abandon_rechecks_real_files_before_counting_coverage(self):
        value, options = self.manual()
        self.qb.lose_ack = True
        self.action("start", token=self.action(**options)["token"], **options)
        self.action("abandon", options["target"])
        self.assertEqual(self.store.covered(self.sub), {1, 2})
        self.assertEqual(self.qb.calls, [(value, options["target"])])
        self.assertFalse(self.store.current(self.sid)["active"])
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)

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

    def test_preview_binds_retention_and_cleanup_snapshot(self):
        self.job(1)
        plan = self.action()
        self.assertEqual(plan["retention"], "restart")
        self.assertEqual(plan["cleanup"]["days"], 30)
        for mode in (None, False, {}, "", "unknown"):
            with self.subTest(mode=mode), self.assertRaisesRegex(Problem, "清理"):
                self.action(retention=mode)
        for mode in ("keep", "disable"):
            with self.assertRaisesRegex(Problem, "重新预览"):
                self.action("start", retention=mode, token=plan["token"])
        self.store.write("UPDATE cleanup_rules SET days=7")
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", token=plan["token"])
        plan = self.action()
        self.store.write("UPDATE cleanup_files SET pinned=1")
        with self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", token=plan["token"])
        plan = self.action(retention="keep")
        find_many = self.qb.find_many

        def concurrent_edit():
            self.store.write("UPDATE cleanup_files SET pinned=0")
            return find_many()

        with patch.object(self.qb, "find_many", side_effect=concurrent_edit), self.assertRaisesRegex(Problem, "重新预览"):
            self.action("start", retention="keep", token=plan["token"])
        self.assertFalse(self.qb.calls)

    def test_retry_inherits_confirmed_retention_and_applies_only_on_success(self):
        self.qb.fail = self.job(1)
        plan = self.action(retention="disable")
        self.action("start", token=plan["token"], retention="disable")
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 30}])
        self.qb.fail = None
        self.app = Application(Store(self.root), "test", qb_factory=lambda _: self.qb)
        with self.assertRaisesRegex(Problem, "清理"):
            self.action("retry", retention="keep")
        self.action("retry")
        self.assertFalse(self.status())
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 0}])
        self.assertEqual(self.store.rows("SELECT included FROM cleanup_files"), [{"included": 0}])

    def test_legacy_retry_uses_safe_default(self):
        self.qb.fail = self.job(1)
        self.start()
        plan = json.loads(self.store.rows("SELECT plan FROM subscription_moves")[0]["plan"])
        del plan["retention"]
        self.store.write("UPDATE subscription_moves SET plan=?", (json.dumps(plan),))
        self.qb.fail = None
        self.action("retry")
        self.assertFalse(self.status())
        self.assertIsNotNone(self.store.rows("SELECT extend_until FROM cleanup_files")[0]["extend_until"])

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

    def test_submission_ownership_is_checked_even_without_cleanup_tag(self):
        h = self.job(1)
        owner = dict(hash=h, tag="colafollow-" + "a" * 32, added=ADDED,
                     downloader=fingerprint(["http://offline", ""]))
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"owner": owner}),))
        with self.assertRaisesRegex(Problem, "归属"):
            self.action()
        self.qb.rows[h]["tags"] = owner["tag"]
        with patch.dict(self.qb.rows[h], added_on=ADDED + 1), self.assertRaisesRegex(Problem, "归属"):
            self.action()
        config = self.store.config()
        self.store.save_config({**config, "qb_url": "http://other"})
        with self.assertRaisesRegex(Problem, "归属"):
            self.action()
        self.assertFalse(self.qb.calls)
        self.store.save_config(config)
        self.start()
        self.assertEqual(self.qb.calls, [(h, NEW)])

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
        with patch.object(self.qb, "find", side_effect=Problem("下载器已离线")):
            self.action("abandon")
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(h, NEW), (self.qb.fail, NEW)])
        self.assertEqual(self.store.current(self.sid)["active"], 0)
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.assertEqual(self.store.rows("SELECT days FROM cleanup_rules"), [{"days": 0}])
        rows = self.store.rows("SELECT * FROM jobs ORDER BY id")
        self.assertEqual([j["actual_path"] for j in rows], [NEW, ""])
        self.assertIn("未确认", rows[1]["layout_warning"])

    def test_abandon_reconciles_lost_ack_and_allows_another_target(self):
        h = self.job(1)
        self.qb.lose_ack = True
        self.start()
        self.action("abandon")
        self.assertEqual(self.store.rows("SELECT save_path,actual_path FROM jobs"),
                         [dict(save_path=NEW, actual_path=NEW)])
        self.qb.lose_ack = False
        self.start("/third")
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(h, NEW), (h, "/third")])

    def test_abandon_cannot_claim_readded_task(self):
        h = self.job(1)
        self.qb.lose_ack = True
        self.start()
        self.qb.rows[h]["added_on"] += 1
        self.action("abandon")
        self.assertEqual(self.store.rows("SELECT actual_path FROM jobs"), [dict(actual_path="")])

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

    def test_episode_completed_mid_batch_must_still_seed_on_retry(self):
        first, second = self.job(1), self.job(2)
        self.qb.rows[second].update(progress=.4, state="downloading")
        move = self.qb.set_location

        def interrupted(value, path):
            move(value, path)
            if value == first:
                self.qb.rows[second].update(progress=1, state="stalledUP")
            else:
                # This checkpoint must already be durable when qB receives the POST.
                plan = json.loads(self.store.rows("SELECT plan FROM subscription_moves")[0]["plan"])
                self.assertTrue(plan["tasks"][1]["seeding"])
                self.qb.rows[second].update(state="stoppedUP")

        with patch.object(self.qb, "set_location", side_effect=interrupted):
            self.start()
        self.assertIn("做种已停止", self.status()["message"])
        self.app = Application(Store(self.root), "test", qb_factory=lambda _: self.qb)
        with self.assertRaisesRegex(Problem, "做种已停止"):
            self.action("retry")
        self.assertEqual(self.store.current(self.sid)["save_path"], OLD)
        self.qb.rows[second].update(state="stalledUP")
        self.action("retry")
        self.assertFalse(self.status())
        self.assertEqual(self.qb.calls, [(first, NEW), (second, NEW)])

    def test_arrival_progress_is_also_a_floor_after_late_recheck(self):
        h = self.job(1)
        self.qb.rows[h].update(progress=.4, state="downloading")
        move = self.qb.set_location

        def advance(value, path):
            move(value, path)
            self.qb.rows[h].update(progress=.8)

        with patch.object(self.qb, "set_location", side_effect=advance), \
                patch("app.move.time.sleep", side_effect=lambda _: self.qb.rows[h].update(progress=.5)):
            self.start()
        self.assertIn("进度降低", self.status()["message"])
        with self.assertRaisesRegex(Problem, "进度降低"):
            self.action("retry")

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
