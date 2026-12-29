"""Exercise the real reservation, scheduling and confirmation flows with an offline qB."""
import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.cleanup import DAY
from app.clients import Problem
from app.server import Application
from app.state import Store


class LocalQB:
    base, user = "offline://test", "test"

    def __init__(self):
        self.tasks, self.paths, self.torrents = {}, {}, {}
        self.removed = []

    def add(self, torrent, save_path, stopped=False, tag=""):
        h = hashlib.sha1(torrent[7:-1]).hexdigest()
        self.torrents[h] = torrent
        self.tasks[h] = dict(hash=h, tags=tag, save_path=save_path, added_on=int(time.time()),
                             content_path=save_path + "/" + self.paths[h].name,
                             state="downloading", progress=0, seeding_time=0)

    def find(self, h):
        return self.tasks.get(h)

    def all_for_cleanup(self):
        return list(self.tasks.values())

    def seeding_rows(self):
        # Three unrelated healthy torrents allow the ordinary retention cases.
        other = [dict(hash=f"{n:040x}", state="stalledUP", progress=1) for n in range(1, 4)]
        return [dict(r, trackers=[dict(url="https://tracker.colapt.com/announce", status=2)])
                for r in [*other, *self.tasks.values()]]

    def files(self, h):
        return [dict(name=self.paths[h].name, progress=self.tasks[h]["progress"], size=4)]

    def mark_for_cleanup(self, h, tag):
        self.tasks[h]["tags"] = ", ".join(filter(None, (self.tasks[h]["tags"], tag)))

    def export_torrent(self, h):
        return self.torrents[h]

    def remove_with_files(self, h):
        self.removed.append(h)
        self.paths[h].unlink()
        del self.tasks[h]


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "media" / "show"
        self.folder.mkdir(parents=True)
        self.qb = LocalQB()
        self.clock = self.enterContext(patch("time.time", return_value=1_800_000_000))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.folder.parent),
                                     COLA_QB_ROOT="/downloads"))
        self.reload_app()
        self.store.save_config({"api_key": "unused"})
        self.sid = self.subscribe()
        self.sub = self.store.current(self.sid)

    def reload_app(self):
        self.store = Store(self.root / "state")
        self.app = Application(self.store, "test", site_factory=None, qb_factory=lambda _: self.qb)

    def subscribe(self):
        return self.app.subscribe_media({"media_id": "show", "title": "Show", "category": "tv"},
                                        {"season": 1, "start": 1, "save_path": "/downloads/show",
                                         "resolutions": []})

    def episode(self, n, complete=True):
        # Real single-file v1 metainfo for a four-byte fixture.
        path = self.folder / f"E{n:02}.mkv"
        payload = n.to_bytes(4)
        info = (b"d6:lengthi4e4:name7:" + path.name.encode() + b"12:piece lengthi16384e6:pieces20:"
                + hashlib.sha1(payload).digest() + b"e")
        h = hashlib.sha1(info).hexdigest()
        self.qb.paths[h] = path
        site = SimpleNamespace(torrent=lambda _: b"d4:info" + info + b"e")
        job = self.store.reserve(self.sub, {"id": n, "release_name": path.name}, {n}, h, str(n))
        self.assertTrue(self.app.tracker.deliver(job, site, self.qb, self.sub))
        path.write_bytes(payload)
        if complete:
            self.complete(h)
        return SimpleNamespace(id=job["id"], hash=h, path=path)

    def complete(self, h):
        self.qb.tasks[h].update(progress=1, state="stalledUP", completion_on=int(time.time()))

    def action(self, action, **data):
        return self.app.action("/api/cleanup", {"id": self.sid, "action": action, **data})

    def configure(self, days, **values):
        preview = self.action("preview", days=days, **values)
        self.action("save", days=days, token=preview["token"], **values)
        return preview["affected"]

    def status(self, episode):
        return next(i["cleanup"] for i in self.action("list")["items"] if i["id"] == episode.id)

    def change(self, episode, action, **values):
        self.action(action, job_id=episode.id, version=self.status(episode)["version"], **values)

    def cycle(self, days=0):
        self.clock.return_value += days * DAY
        self.app.cleanup.cycle()

    def test_same_cycle_seeding_floor_and_recovery(self):
        self.app.seeding.save(4)
        self.reload_app()
        episodes = [self.episode(n) for n in (1, 2, 3)]
        self.cycle(31)
        self.assertEqual(len(self.qb.removed), 2)
        kept, = [e for e in episodes if e.path.exists()]
        self.assertIn("最低 4", self.status(kept)["reason"])
        self.app.seeding.save(3)
        self.cycle()
        self.assertFalse(kept.path.exists())

    def test_ambiguous_deletion_is_not_counted_as_a_seed(self):
        self.app.seeding.save(4)
        self.episode(1)
        self.episode(2)
        with patch.object(self.qb, "remove_with_files", side_effect=Problem("timeout")) as remove:
            self.cycle(31)
            self.cycle(1)
        remove.assert_called_once()
        self.assertEqual(len(self.qb.tasks), 2)

    def test_no_inventory_no_deletion(self):
        e = self.episode(1)
        with patch.object(self.qb, "seeding_rows", side_effect=Problem("无法连接下载器")):
            self.cycle(31)
        self.assertIn("做种保护", self.status(e)["reason"])
        self.assertTrue(e.path.exists())
        self.assertFalse(self.qb.removed)

    def test_seed_disappearing_during_hash_cancels_automatic_cleanup(self):
        e = self.episode(1)
        healthy = self.qb.seeding_rows()
        with patch.object(self.qb, "seeding_rows", side_effect=[healthy, healthy[1:]]):
            self.cycle(31)
        self.assertIn("最低 3", self.status(e)["reason"])
        self.assertTrue(e.path.exists())
        self.assertFalse(self.qb.removed)

    def retrack(self, episode, disposition):
        return self.app.action("/api/retrack", dict(id=self.sid, job_id=episode.id,
                               version=self.status(episode)["version"], disposition=disposition))

    def test_retrack_protects_original_even_if_history_is_included_later(self):
        original = self.episode(1)
        self.cycle()
        self.retrack(original, "keep")
        self.reload_app()
        self.assertEqual(self.status(original)["state"], "invalid")
        self.assertFalse(self.status(original)["eligible_history"])
        self.configure(1, include_history=True)
        self.cycle(35)
        self.assertTrue(original.path.is_file())
        self.assertIn(original.hash, self.qb.tasks)
        self.assertEqual(self.store.covered(self.sub), set())

    def test_retrack_delete_verifies_content_and_only_removes_the_selected_episode(self):
        original, other = self.episode(1), self.episode(2)
        self.cycle()
        original.path.write_bytes(b"oops")
        with self.assertRaises(Problem):
            self.retrack(original, "files")
        self.assertEqual(self.store.covered(self.sub), {1, 2})
        self.assertEqual(self.qb.removed, [])
        self.retrack(other, "files")
        self.assertEqual(self.qb.removed, [other.hash])
        self.assertEqual(original.path.read_bytes(), b"oops")
        self.assertFalse(other.path.exists())
        self.assertEqual(self.store.covered(self.sub), {1})

    def test_cleanup_uses_episode_path_after_partial_move(self):
        self.episode(1)
        self.cycle(3)
        self.store.write("UPDATE subscriptions SET save_path=? WHERE id=?", ("/downloads/other", self.sid))
        self.assertEqual(self.app.dashboard()["cleanup_qb_root"], "/downloads")
        episode = self.action("list")["items"][0]
        self.assertEqual(episode["save_path"], "/downloads/show")
        self.assertEqual(self.action("preview", days=2)["affected"][0]["save_path"], "/downloads/show")

    def test_dates_use_each_completion_and_shortening_requires_matching_preview(self):
        self.assertEqual(self.action("list")["cleanup"]["days"], 30)
        one, two = self.episode(1), self.episode(2, complete=False)
        self.cycle(3)
        self.complete(two.hash)
        self.cycle(1)
        self.assertEqual(self.status(one)["due_at"], time.time() + 26 * DAY)
        self.assertEqual(self.status(two)["due_at"], time.time() + 29 * DAY)
        preview = self.action("preview", days=2)
        self.assertEqual([item["id"] for item in preview["affected"]], [one.id])
        with self.assertRaises(Problem):
            self.action("save", days=1, token=preview["token"])
        self.assertFalse(self.qb.removed)
        self.action("save", days=2, token=preview["token"])
        self.cycle()
        self.assertEqual(self.qb.removed, [one.hash])
        self.assertEqual(self.status(one)["state"], "deleted")
        self.assertTrue(two.path.exists())
        self.assertEqual(self.store.covered(self.sub), {1, 2})

    def test_only_newer_completed_episode_can_evict_latest(self):
        self.configure(1, keep=1)
        two, one, three = self.episode(2), self.episode(1), self.episode(3, complete=False)
        self.cycle(2)
        self.assertEqual(self.qb.removed, [one.hash])
        self.assertEqual(self.status(two)["state"], "protected")
        with self.assertRaises(Problem):
            self.change(two, "delete")
        self.complete(three.hash)
        self.cycle()
        self.assertEqual(self.qb.removed, [one.hash, two.hash])
        self.assertEqual(self.status(three)["state"], "protected")

    def test_move_preview_and_restart_preserve_pins_manual_extensions_and_exclusions(self):
        first, pinned, extended, excluded = [self.episode(i) for i in range(1, 5)]
        self.cycle()
        self.change(pinned, "pin")
        self.change(extended, "extend", days=90)
        original = self.status(extended)["due_at"]
        self.store.write("UPDATE cleanup_files SET included=0 WHERE job_id=?", (excluded.id,))
        self.clock.return_value += 5 * DAY
        later = self.episode(5)
        self.cycle()
        self.clock.return_value += 26 * DAY
        report = self.app.cleanup.move_preview(self.sid)
        self.assertEqual((report["overdue"], report["soon"]), (1, 1))
        with self.store.db() as db:
            self.app.cleanup.apply_move(db, self.sid, "restart")
        self.reload_app()
        self.cycle()
        self.assertEqual(self.status(pinned)["state"], "pinned")
        self.assertEqual(self.status(extended)["due_at"], original)
        self.assertEqual(self.status(excluded)["state"], "unmanaged")
        for item in (first, later):
            self.assertEqual(self.status(item)["due_at"], time.time() + 30 * DAY)
        self.assertFalse(self.qb.removed)
        self.cycle(31)
        self.assertCountEqual(self.qb.removed, [first.hash, later.hash])

    def test_move_keep_and_disable_never_enroll_old_files(self):
        one = self.episode(1)
        self.cycle(10)
        before = self.status(one)["due_at"]
        with self.store.db() as db:
            self.app.cleanup.apply_move(db, self.sid, "keep")
        self.assertEqual(self.status(one)["due_at"], before)
        with self.store.db() as db:
            self.app.cleanup.apply_move(db, self.sid, "disable")
        self.assertEqual(self.action("list")["cleanup"]["days"], 0)
        self.episode(2)
        self.configure(1)
        self.cycle(60)
        self.assertFalse(self.qb.removed)

    def test_pin_extend_and_stale_single_item_action(self):
        one, two = self.episode(1), self.episode(2)
        self.cycle()
        version = self.status(one)["version"]
        self.change(one, "pin")
        self.change(two, "extend", days=7)
        with self.assertRaises(Problem):
            self.action("delete", job_id=one.id, version=version)
        self.cycle(31)
        self.assertFalse(self.qb.removed)
        self.change(one, "unpin")
        self.cycle()
        self.assertEqual(self.qb.removed, [one.hash])
        self.cycle(6)
        self.assertEqual(self.qb.removed, [one.hash, two.hash])

    def test_seed_requirement_and_cleanup_while_tracking_paused(self):
        self.configure(1, seed_hours=1)
        one = self.episode(1)
        self.app.action("/api/subscription", {"action": "pause", "id": self.sid})
        self.qb.tasks[one.hash]["seeding_time"] = 3599
        self.cycle(2)
        self.assertFalse(self.qb.removed)
        self.qb.tasks[one.hash]["seeding_time"] = 3600
        self.cycle()
        self.assertEqual(self.qb.removed, [one.hash])

    def test_removed_and_recreated_subscription_cannot_claim_old_files(self):
        one = self.episode(1)
        self.cycle()
        self.app.action("/api/subscription", {"action": "remove", "id": self.sid})
        self.sid = self.subscribe()
        self.reload_app()
        self.assertEqual(self.configure(1, include_history=True), [])
        self.cycle(60)
        self.assertTrue(one.path.is_file())
        self.assertFalse(self.qb.removed)

    def test_reenable_only_schedules_new_reservations(self):
        old = self.episode(1)
        self.cycle()
        self.configure(0)
        interim = self.episode(2)
        self.configure(1)
        new = self.episode(3)
        self.cycle(32)
        self.assertEqual(self.qb.removed, [new.hash])
        self.assertTrue(old.path.is_file() and interim.path.is_file())

    def test_untagged_history_needs_explicit_confirmation_and_fresh_snapshot(self):
        with patch.dict(os.environ, COLA_MEDIA_ROOT=""):
            one = self.episode(1)
        self.cycle(40)
        self.assertFalse(self.qb.removed)
        options = dict(days=30, include_history=True)
        preview = self.action("preview", **options)
        self.assertEqual([i["id"] for i in preview["affected"]], [one.id])
        initial = self.qb.tasks[one.hash]["tags"]
        self.assertNotIn("cola-", initial)
        copy = self.folder / "copy"
        copy.write_bytes(one.path.read_bytes())
        copy.replace(one.path)
        with self.assertRaises(Problem):
            self.action("save", token=preview["token"], **options)
        self.assertEqual(self.qb.tasks[one.hash]["tags"], initial)
        self.configure(**options)
        self.assertIn("cola-", self.qb.tasks[one.hash]["tags"])
        self.cycle()
        self.assertEqual(self.qb.removed, [one.hash])

    def test_mount_loss_blocks_manual_and_scheduled_delete(self):
        one = self.episode(1)
        self.cycle()
        with patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root / "missing")):
            self.cycle(60)
            with self.assertRaises(Problem):
                self.change(one, "delete")
        self.assertFalse(self.qb.removed)
        self.assertTrue(one.path.is_file())

    def test_manual_readd_at_same_time_cannot_enter_history_without_submission_tag(self):
        with patch.dict(os.environ, COLA_MEDIA_ROOT=""):
            one = self.episode(1)
        self.qb.tasks[one.hash]["tags"] = ""
        self.assertFalse(self.configure(1, include_history=True))
        self.cycle(60)
        self.assertTrue(one.path.exists())
        self.assertFalse(self.qb.removed)

    def test_failed_tag_and_readback_do_not_assign_ownership_or_block_retry(self):
        with patch.dict(os.environ, COLA_MEDIA_ROOT=""):
            one = self.episode(1)
        options = dict(days=30, include_history=True)
        token = self.action("preview", **options)["token"]
        original = self.qb.find
        def failure(h, tag):
            self.qb.find = lambda _: (_ for _ in ()).throw(Problem("offline"))
            raise Problem("timeout")
        with patch.object(self.qb, "mark_for_cleanup", side_effect=failure):
            with self.assertRaises(Problem):
                self.action("save", token=token, **options)
        self.qb.find = original
        self.reload_app()
        row = self.app.cleanup._rows(self.sid)[0]
        self.assertFalse(row["owner_tag"] or row["included"])
        self.assertTrue(row["pending_tag"])
        self.assertEqual(len(self.configure(**options)), 1)
        self.assertTrue(self.status(one)["can_delete"])

    def test_lost_tag_acknowledgement_reuses_proof_after_restart(self):
        with patch.dict(os.environ, COLA_MEDIA_ROOT=""):
            one = self.episode(1)
        token = self.action("preview", days=30, include_history=True)["token"]
        def interrupt(h, tag):
            self.qb.tasks[h]["tags"] += ", " + tag
            raise RuntimeError("shutdown")
        with patch.object(self.qb, "mark_for_cleanup", side_effect=interrupt):
            with self.assertRaises(RuntimeError):
                self.action("save", token=token, days=30, include_history=True)
        self.reload_app()
        with patch.object(self.qb, "mark_for_cleanup") as mark:
            self.assertEqual(len(self.configure(30, include_history=True)), 1)
            self.assertTrue(self.status(one)["can_delete"])
            self.assertEqual(mark.call_args.args[1], self.qb.tasks[one.hash]["tags"].split(", ")[1])

    def test_changed_content_before_first_observation_blocks_cleanup(self):
        one = self.episode(1)
        one.path.write_bytes(b"swap")
        self.cycle(31)
        self.assertEqual(self.status(one)["state"], "blocked")
        self.assertFalse(self.qb.removed)
        self.assertEqual(one.path.read_bytes(), b"swap")

    def test_pin_during_file_read_wins(self):
        one = self.episode(1)
        self.cycle()
        with patch("app.cleanup.verify_content", side_effect=lambda *_: self.change(one, "pin")):
            self.cycle(31)
        self.assertEqual(self.status(one)["state"], "pinned")
        self.assertFalse(self.qb.removed)

    def test_process_exit_after_claim_never_reissues_delete(self):
        one = self.episode(1)
        self.cycle()
        with patch.object(self.qb, "remove_with_files", side_effect=RuntimeError("power loss")):
            with self.assertRaises(RuntimeError):
                self.change(one, "delete")
        self.reload_app()
        self.cycle(1)
        self.assertFalse(self.qb.removed)
        self.assertEqual(self.status(one)["state"], "unverified")
        self.assertTrue(one.path.is_file())

    def test_timeout_reconciles_only_after_both_task_and_file_are_gone(self):
        one = self.episode(1)
        self.cycle()
        with patch.object(self.qb, "remove_with_files", side_effect=Problem("timeout")) as request:
            self.change(one, "delete")
            request.assert_called_once_with(one.hash)
        del self.qb.tasks[one.hash]
        self.reload_app()
        self.cycle(1)
        self.assertEqual(self.status(one)["state"], "unverified")
        one.path.unlink()
        self.cycle(1)
        self.assertEqual(self.status(one)["state"], "deleted")
        self.assertFalse(self.qb.removed)

    def test_unconfirmed_deletion_can_be_resolved_only_for_exact_original_task(self):
        one = self.episode(1)
        self.cycle()
        with patch.object(self.qb, "remove_with_files", side_effect=Problem("timeout")) as request:
            self.change(one, "delete")
            with self.assertRaises(Problem):
                self.change(one, "retain")
            self.reload_app()
            self.cycle(1)
            stale = self.app.cleanup._rows(self.sid)[0]
            with patch.dict(self.qb.tasks[one.hash], tags=""):
                with self.assertRaises(Problem):
                    self.change(one, "retain")
            self.assertEqual(self.status(one)["state"], "unverified")
            self.change(one, "retain")
            self.app.cleanup._reconcile(stale, self.qb)
            self.cycle(40)
            request.assert_called_once_with(one.hash)
            self.assertEqual(self.status(one)["state"], "pinned")
            self.assertTrue(one.path.exists())
            self.assertFalse(self.app.cleanup._rows(self.sid)[0]["requested"])

    def test_late_success_reconciles_even_if_cleanup_was_disabled(self):
        one = self.episode(1)
        self.cycle()
        with patch.object(self.qb, "remove_with_files", side_effect=Problem("timeout")):
            self.change(one, "delete")
        self.configure(0)
        del self.qb.tasks[one.hash]
        one.path.unlink()
        self.cycle(1)
        self.assertEqual(self.status(one)["state"], "deleted")
        self.assertFalse(self.qb.removed)

    def test_deleted_newer_file_cannot_evict_last_remaining_episode(self):
        self.configure(1, keep=1)
        first, latest = self.episode(1), self.episode(2)
        self.cycle()
        latest.path.unlink()
        del self.qb.tasks[latest.hash]
        self.cycle(2)
        self.assertTrue(first.path.exists())
        self.assertEqual(self.status(first)["state"], "blocked")
        self.assertFalse(self.qb.removed)

    def test_shorter_retention_preview_before_first_observation(self):
        first = self.episode(1)
        self.clock.return_value += 3 * DAY
        preview = self.action("preview", days=2)
        self.assertEqual([item["id"] for item in preview["affected"]], [first.id])
        self.assertLess(preview["affected"][0]["due_at"], time.time())
        self.assertTrue(first.path.exists())
        self.assertEqual(self.status(first)["state"], "waiting")

    def test_unsubmitted_legacy_pending_can_be_enrolled(self):
        before = self.store.reserve(self.sub, {"id": 2, "release_name": "demo"}, {2}, "b"*40, "2")
        tried = self.store.reserve(self.sub, {"id": 3, "release_name": "another"}, {3}, "c"*40, "3")
        self.store.write("UPDATE jobs SET tried=? WHERE id=?", (time.time(), tried["id"]))
        self.store.write("DELETE FROM cleanup_files")
        self.store.write("DELETE FROM cleanup_rules")
        self.reload_app()
        rows = self.store.rows("SELECT job_id, included, legacy FROM cleanup_files ORDER BY job_id")
        self.assertEqual(rows, [{"job_id": before["id"], "included": 1, "legacy": 0},
                                {"job_id": tried["id"], "included": 0, "legacy": 1}])

    def test_small_disk_delta_is_not_reported_as_full_reclamation_after_removal(self):
        episode = self.episode(1)
        self.cycle()
        with patch("app.cleanup.guard.free_bytes", side_effect=lambda _: 100 + int(bool(self.qb.removed))):
            self.change(episode, "delete")
        record = self.status(episode)
        self.assertEqual(record["freed_bytes"], 1)
        self.assertIn("快照", record["reason"])
        self.app.action("/api/subscription", {"action": "remove", "id": self.sid})
        history = self.app.dashboard()["history"][0]
        self.assertEqual(history["cleanup"]["state"], "deleted")
        self.assertFalse(history["cleanup"]["can_manage"])
