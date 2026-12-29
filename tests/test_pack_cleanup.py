"""Isolated SQLite, temporary videos and a strictly offline qBittorrent double."""
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import pack_cleanup, pack_download
from app.cleanup import DAY
from app.clients import Problem
from app.replacement import downloader
from app.server import Application
from app.state import Store


class OfflineQB:
    base, user = "offline://test", "test"

    def __init__(self):
        self.tasks, self.manifest, self.removed = {}, {}, []

    def find(self, value):
        return self.tasks.get(value)

    def all_for_cleanup(self):
        return list(self.tasks.values())

    def seeding_rows(self):
        other = [dict(hash=f"{n:040x}", state="uploading", progress=1) for n in range(1, 4)]
        return [dict(r, trackers=[dict(url="https://tracker.colapt.com/announce", status=2)])
                for r in [*other, *self.tasks.values()]]

    def files(self, value):
        return self.manifest[value]

    def remove_without_files(self, value):
        self.removed.append(value)
        del self.tasks[value]

    def remove_with_files(self, value):
        raise AssertionError("whole-torrent deletion must never run on selected episodes")


class PackCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.qb = OfflineQB()
        self.clock = self.enterContext(patch("time.time", return_value=1_800_000_000))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.media), COLA_QB_ROOT="/downloads",
                                     COLA_PACK_WRITE_ROOT=""))
        self.reload()
        self.store.save_config({"api_key": "unused"})
        self.sid = self.subscribe()
        self.value = "d" * 40
        entries = []
        for episode in (1, 2, 3):
            payload = bytes([episode]) * 8192
            proof = dict(start=0, stop=len(payload), piece_length=len(payload),
                         digest=hashlib.sha256(hashlib.sha1(payload).digest()).hexdigest())
            entries.append(dict(episode=episode, name=f"season/E{episode:02}.mkv", size=len(payload), proof=proof))
        pack_download.reserve(self.store, self.store.current(self.sid), {"id": 1, "release_name": "Show S01E01-03"},
                              self.value, entries, {2, 3}, self.qb)
        self.jobs = {}
        self.files = {}
        self.manifest = self.qb.manifest[self.value] = []
        for index, entry in enumerate(entries):
            n = entry["episode"]
            self.manifest.append(dict(index=index, name=entry["name"], size=entry["size"],
                                      progress=int(n != 1), priority=int(n != 1)))
        with self.store.db() as db:
            for row in db.execute("SELECT j.*,c.owner_tag FROM jobs j JOIN cleanup_files c ON c.job_id=j.id"):
                self.path = row["save_path"]
                self.directory = self.media / self.path.removeprefix("/downloads/")
                self.tag = row["owner_tag"]
                n = int(row["label"])
                self.jobs[n] = row["id"]
                meta = json.loads(row["pack_json"])
                meta["index"] = n - 1
                self.files[n] = self.directory / meta["name"]
                self.files[n].parent.mkdir(parents=True, exist_ok=True)
                self.files[n].write_bytes(bytes([n]) * meta["size"])
                db.execute("UPDATE jobs SET state='sent',tried=?,actual_path=save_path,pack_json=? WHERE id=?",
                           (time.time(), json.dumps(meta), row["id"]))
            db.execute("DELETE FROM pack_pending")
        self.task = self.qb.tasks[self.value] = dict(hash=self.value, save_path=self.path, content_path=self.path,
                                                    state="stalledUP", progress=1, seeding_time=3600,
                                                    added_on=int(time.time()), completion_on=int(time.time()), tags=self.tag)
        self.extra = self.files[2].with_suffix(".srt")
        self.extra.write_bytes(b"not a video")

    def reload(self):
        self.store = Store(self.root / "db")
        self.app = Application(self.store, "test", site_factory=None, qb_factory=lambda _: self.qb)

    def subscribe(self):
        return self.app.subscribe_media({"media_id": "show", "title": "Show", "category": "tv"},
                                        {"season": 1, "start": 2, "save_path": "/downloads/show", "resolutions": []})

    def mapped(self):
        # Local unprivileged tests cannot create two bind mounts. Exercise real
        # openat, fstat, digest, access, unlink and SQLite via the same directory.
        return self.enterContext(patch.object(pack_cleanup, "_mounts",
                                              return_value=(Path("/downloads"), self.media, self.media)))

    def action(self, action, **data):
        return self.app.action("/api/cleanup", {"id": self.sid, "action": action, **data})

    def status(self, n):
        return next(r["cleanup"] for r in self.action("list")["items"] if r["id"] == self.jobs[n])

    def change(self, n, action, **data):
        return self.action(action, job_id=self.jobs[n], version=self.status(n)["version"], **data)

    def configure(self, **values):
        preview = self.action("preview", **values)
        self.action("save", token=preview["token"], **values)
        return preview["affected"]

    def cycle(self, days=0):
        self.clock.return_value += days * DAY
        self.app.cleanup.cycle()

    def assert_untouched(self):
        self.assertFalse(self.qb.removed)
        self.assertTrue(all(p.exists() for p in self.files.values()))
        self.assertEqual(self.extra.read_bytes(), b"not a video")

    def test_floor_stops_first_detach_but_does_not_block_detached_files(self):
        self.mapped()
        self.app.seeding.save(4)
        self.cycle(31)
        self.assert_untouched()
        for n in self.jobs:
            self.assertIn("最低 4", self.status(n)["reason"])
            self.assertFalse(self.status(n)["detached"])
        self.app.seeding.save(3)
        with patch.object(self.qb, "seeding_rows", wraps=self.qb.seeding_rows) as inventory:
            self.cycle()
            self.assertEqual(inventory.call_count, 2)  # Before hashing and before detach, never for the sibling.
        self.assertEqual(self.qb.removed, [self.value])
        self.assertTrue(all(not p.exists() for p in self.files.values()))

    def test_read_only_and_bad_mount_still_record_snapshots_but_never_detach(self):
        wrong = self.root / "wrong"
        wrong.mkdir()
        link = self.root / "link"
        link.symlink_to(self.media)
        for value in ("", str(wrong), str(self.media), str(link)):
            with self.subTest(value=value), patch.dict(os.environ, COLA_PACK_WRITE_ROOT=value):
                self.cycle(31)
                self.assert_untouched()
                status = self.status(2)
                self.assertEqual(status["state"], "blocked")
                self.assertTrue(status["reason"])
                self.assertIsNotNone(status["due_at"])
                self.assertFalse(status["can_delete"])
                with self.assertRaises(Problem):
                    self.change(2, "delete")
        self.mapped()
        with patch("os.access", return_value=False):
            self.cycle()
            self.assert_untouched()

    def test_same_cycle_due_only_unlinks_selected_videos_once(self):
        self.mapped()
        self.cycle(31)
        self.assertEqual(self.qb.removed, [self.value])
        for n in self.jobs:
            self.assertEqual(self.status(n)["state"], "deleted")
            self.assertTrue(self.status(n)["detached"])
            self.assertFalse(self.files[n].exists())
        self.assertEqual(self.extra.read_bytes(), b"not a video")
        self.assertEqual(self.store.covered(self.store.current(self.sid)), {2, 3})
        self.reload()
        self.cycle(1)
        self.assertEqual(self.qb.removed, [self.value])

    def test_submission_proof_rejects_close_timestamp_and_mixed_ownership(self):
        self.mapped()
        proof = dict(hash=self.value, tag=self.tag, added=self.task["added_on"], downloader=downloader(self.qb))
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"owner": proof}),))
        with patch.dict(self.task, added_on=proof["added"] - 1):
            self.cycle(31)
            self.assert_untouched()
            self.assertEqual(self.status(2)["state"], "blocked")
        self.store.write("UPDATE jobs SET speed_json='' WHERE label='3'")
        self.cycle()
        self.assert_untouched()
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"owner": proof}),))
        self.cycle()
        self.assertEqual(self.qb.removed, [self.value])
        self.assertEqual(self.status(2)["state"], "deleted")
        self.assertEqual(self.status(3)["state"], "deleted")
        self.assertTrue(self.extra.exists())

    def test_early_finish_has_independent_deadline_but_waits_for_sibling(self):
        self.mapped()
        self.task.update(state="downloading", progress=.65, completion_on=-1)
        self.manifest[2]["progress"] = .3
        self.cycle(1)
        first = self.clock.return_value
        self.reload()
        self.cycle(31)
        self.assert_untouched()
        self.assertFalse(self.status(2)["can_delete"])
        self.task.update(state="stalledUP", progress=1, completion_on=int(self.clock.return_value))
        self.manifest[2]["progress"] = 1
        self.cycle()
        self.assertEqual(self.status(2)["due_at"], first + 30 * DAY)
        self.assertFalse(self.files[2].exists())
        self.assertEqual(self.status(3)["due_at"], self.clock.return_value + 30 * DAY)
        self.assertTrue(self.files[3].exists())
        self.assertTrue(self.extra.exists())

    def test_partial_observation_is_discarded_when_identical_video_is_recreated(self):
        self.mapped()
        self.task.update(state="downloading", progress=.65, completion_on=-1)
        self.manifest[2]["progress"] = .3
        self.cycle(1)
        self.clock.return_value += 31 * DAY
        self.task.update(state="stalledUP", progress=1, completion_on=int(self.clock.return_value))
        self.manifest[2]["progress"] = 1
        temp = self.directory / "newfile"
        temp.write_bytes(self.files[2].read_bytes())
        temp.replace(self.files[2])
        self.cycle()
        self.assert_untouched()
        self.assertEqual(self.status(2)["due_at"], self.clock.return_value + 30 * DAY)

    def test_move_keep_preserves_early_deadline_only_after_reverification(self):
        self.mapped()
        self.task.update(state="downloading", progress=.65, completion_on=-1)
        self.manifest[2]["progress"] = .3
        self.cycle(1)
        first = self.clock.return_value
        self.clock.return_value += 2 * DAY
        self.task.update(state="stalledUP", progress=1, completion_on=int(self.clock.return_value))
        self.manifest[2]["progress"] = 1
        self.cycle()
        self.assertEqual(self.status(2)["due_at"], first + 30 * DAY)
        with self.store.db() as db:
            self.app.cleanup.apply_move(db, self.sid, "keep")
            db.execute("UPDATE cleanup_files SET snapshot=NULL")
        self.assertIsNone(self.status(2)["due_at"])
        temp = self.directory / "copy"
        temp.write_bytes(self.files[2].read_bytes())
        temp.replace(self.files[2])
        self.reload()
        self.cycle()
        self.assertEqual(self.status(2)["due_at"], first + 30 * DAY)
        self.assertEqual(self.status(3)["due_at"], first + 32 * DAY)
        self.cycle(1)
        with self.store.db() as db:
            self.app.cleanup.apply_move(db, self.sid, "restart")
            db.execute("UPDATE cleanup_files SET snapshot=NULL")
        self.cycle()
        self.assertEqual(self.status(2)["due_at"], self.clock.return_value + 30 * DAY)
        self.assertEqual(self.status(3)["due_at"], self.clock.return_value + 30 * DAY)
        self.assert_untouched()

    def test_manual_single_delete_then_restart_preserves_pinned_sibling(self):
        self.mapped()
        self.change(3, "pin")
        self.cycle()
        self.change(2, "delete")
        self.assertFalse(self.files[2].exists())
        self.assertTrue(self.status(3)["detached"])
        self.reload()
        self.cycle(40)
        self.assertTrue(self.files[3].exists())
        self.change(3, "unpin")
        self.cycle()
        self.assertFalse(self.files[3].exists())
        self.assertEqual(self.qb.removed, [self.value])
        self.assertTrue(self.extra.exists())

    def test_keep_latest_extension_and_seed_time(self):
        self.mapped()
        self.configure(days=1, keep=1, seed_hours=2)
        self.cycle()
        self.change(2, "extend", days=2)
        with self.assertRaises(Problem):
            self.change(2, "delete")
        self.cycle(2)
        self.assert_untouched()
        self.cycle(2)
        self.assert_untouched()
        self.task["seeding_time"] = 7200
        self.cycle()
        self.assertFalse(self.files[2].exists())
        self.assertEqual(self.status(3)["state"], "protected")
        self.configure(days=1, keep=0, seed_hours=3)
        self.cycle()
        self.assertTrue(self.files[3].exists())
        self.configure(days=1, keep=0, seed_hours=2)
        self.cycle()
        self.assertFalse(self.files[3].exists())

    def test_changed_selection_or_incomplete_sibling_prevents_detachment(self):
        self.mapped()
        self.cycle()
        for item, changes in ((self.task, dict(tags="")), (self.task, dict(state="moving")),
                              (self.task, dict(save_path="/other")), (self.task, dict(added_on=1)),
                              (self.manifest[0], dict(priority=1)), (self.manifest[1], dict(size=2)),
                              (self.manifest[2], dict(index=5)), (self.manifest[2], dict(name="../file.mkv")),
                              (self.manifest[2], dict(progress=.5)), (self.manifest[2], dict(priority=0))):
            with self.subTest(changes=changes), patch.dict(item, changes):
                self.cycle(32)
                self.assert_untouched()
        self.cycle()
        self.assertEqual(self.qb.removed, [self.value])

    def test_exclusive_group_and_unsafe_files(self):
        self.mapped()
        self.cycle()
        other = "f" * 40
        self.qb.tasks[other] = dict(hash=other, save_path="/downloads")
        self.qb.manifest[other] = [dict(name=self.path.removeprefix("/downloads/").upper() + "/season/E02.mkv")]
        self.cycle(31)
        self.assert_untouched()
        del self.qb.tasks[other]
        os.link(self.files[2], self.directory / "alias.mkv")
        self.cycle()
        self.assert_untouched()
        (self.directory / "alias.mkv").unlink()
        self.files[2].rename(self.directory / "copy")
        self.files[2].symlink_to(self.directory / "copy")
        self.cycle()
        self.assert_untouched()

    def test_same_size_replacement_before_first_observation(self):
        self.mapped()
        self.files[3].write_bytes(b"x" * 8192)
        self.cycle(31)
        self.assert_untouched()
        self.assertEqual(self.status(3)["state"], "blocked")

    def test_same_size_replacement_after_detach_and_readded_task(self):
        self.mapped()
        self.cycle()
        self.change(2, "delete")
        self.qb.tasks[self.value] = self.task
        self.cycle(31)
        self.assertTrue(self.files[3].exists())
        del self.qb.tasks[self.value]
        replacement = self.directory / "replacement"
        replacement.write_bytes(b"x" * 8192)
        replacement.replace(self.files[3])
        self.reload()
        self.cycle()
        self.assertEqual(self.files[3].read_bytes(), b"x" * 8192)
        self.assertEqual(self.qb.removed, [self.value])

    def test_disappearing_task_without_detach_and_recreated_subscription(self):
        self.mapped()
        self.cycle()
        del self.qb.tasks[self.value]
        self.cycle(32)
        self.assert_untouched()
        self.qb.tasks[self.value] = self.task
        self.app.action("/api/subscription", {"action": "remove", "id": self.sid})
        self.sid = self.subscribe()
        self.reload()
        self.assertEqual(self.configure(days=1, include_history=True), [])
        self.cycle(1)
        self.assert_untouched()

    def test_disabled_rule_does_not_adopt_history_or_unmapped_files(self):
        self.mapped()
        self.configure(days=0)
        self.configure(days=1)
        self.cycle(32)
        self.assert_untouched()
        self.store.write("UPDATE cleanup_files SET downloader=''")
        self.assertEqual(self.configure(days=1, include_history=True), [])
        self.cycle()
        self.assert_untouched()

    def test_explicit_history_requires_unchanged_preview_and_binding(self):
        self.mapped()
        self.configure(days=0)
        self.cycle(32)
        options = dict(days=1, include_history=True)
        preview = self.action("preview", **options)
        self.assertEqual({row["id"] for row in preview["affected"]}, set(self.jobs.values()))
        with patch.dict(self.manifest[1], index=7), self.assertRaises(Problem):
            self.action("save", token=preview["token"], **options)
        self.cycle()
        self.assert_untouched()
        self.configure(**options)
        self.cycle()
        self.assertFalse(any(path.exists() for path in self.files.values()))
        self.assertEqual(self.qb.removed, [self.value])

    def test_missing_piece_proof_refuses_first_binding(self):
        self.mapped()
        job = self.jobs[3]
        entry = json.loads(self.store.rows("SELECT pack_json FROM jobs WHERE id=?", (job,))[0]["pack_json"])
        del entry["proof"]
        self.store.write("UPDATE jobs SET pack_json=? WHERE id=?", (json.dumps(entry), job))
        self.cycle(32)
        self.assert_untouched()
        self.assertEqual(self.status(3)["state"], "blocked")

    def test_symlinked_directory_and_case_alias_are_refused(self):
        self.mapped()
        self.cycle()
        with patch.dict(self.manifest[0], name=self.manifest[2]["name"].upper()):
            self.cycle(31)
            self.assert_untouched()
        base = self.files[2].parent
        actual = self.directory / "copy"
        base.rename(actual)
        base.symlink_to(actual)
        self.cycle()
        self.assert_untouched()

    def test_interrupted_detach_never_reissued(self):
        self.mapped()
        self.cycle()
        with patch.object(self.qb, "remove_without_files", side_effect=RuntimeError("crash")) as remove:
            with self.assertRaises(RuntimeError):
                self.change(2, "delete")
            self.reload()
            self.cycle(32)
            remove.assert_called_once()
        self.assert_untouched()

    def test_unconfirmed_detach_never_deletes_or_retries(self):
        self.mapped()
        self.cycle()
        with patch.object(self.qb, "remove_without_files", side_effect=Problem("timeout")) as remove:
            self.cycle(31)
            self.reload()
            self.cycle()
            remove.assert_called_once()
        self.assert_untouched()

    def test_crash_after_detach_does_not_retry_an_unconfirmed_unlink(self):
        self.mapped()
        self.cycle()
        with patch.object(self.app.cleanup.packs, "unlink", side_effect=RuntimeError("power loss")):
            with self.assertRaises(RuntimeError):
                self.change(2, "delete")
        self.reload()
        self.cycle(31)
        self.assertEqual(self.status(2)["state"], "unverified")
        self.assertEqual(self.qb.removed, [self.value])
        self.assertTrue(self.files[2].exists())
        self.assertTrue(self.files[3].exists())

    def test_retain_after_interrupted_unlink_rechecks_video_and_qb(self):
        self.mapped()
        self.cycle()
        with patch.object(self.app.cleanup.packs, "unlink", side_effect=Problem("interrupted")):
            self.change(2, "delete")
        self.assertEqual(self.status(2)["state"], "unverified")
        with self.assertRaisesRegex(Problem, "一分钟"):
            self.change(2, "retain")
        self.clock.return_value += 61
        self.reload()
        with patch.dict(self.qb.tasks, {self.value: self.task}), self.assertRaisesRegex(Problem, "重新出现"):
            self.change(2, "retain")
        self.change(2, "retain")
        self.assertEqual(self.status(2)["state"], "pinned")
        self.cycle(32)
        self.assertTrue(self.files[2].exists())
        self.assertFalse(self.files[3].exists())
        self.assertTrue(self.extra.exists())
        self.assertEqual(self.qb.removed, [self.value])

    def test_retain_does_not_adopt_a_replaced_pack_file(self):
        self.mapped()
        self.cycle()
        with patch.object(self.app.cleanup.packs, "unlink", side_effect=Problem("interrupted")):
            self.change(2, "delete")
        self.clock.return_value += 61
        self.files[2].write_bytes(b"x" * 8192)
        with self.assertRaises(Problem):
            self.change(2, "retain")
        self.assertEqual(self.status(2)["state"], "unverified")
        self.assertTrue(self.files[2].exists())

    def test_pin_during_preflight_wins_over_pending_manual_delete(self):
        self.mapped()
        self.cycle()
        original = hashlib.file_digest

        def pin(video, kind):
            if not self.status(2)["pinned"]:
                self.change(2, "pin")
            return original(video, kind)

        with patch("hashlib.file_digest", side_effect=pin), self.assertRaises(Problem):
            self.change(2, "delete")
        self.assert_untouched()
        self.assertTrue(self.status(2)["pinned"])

    def test_changed_protected_sibling_during_detach_prevents_deletion(self):
        self.mapped()
        self.configure(days=1, keep=1)
        self.cycle()
        original = self.qb.remove_without_files

        def detach(value):
            original(value)
            self.files[3].write_bytes(b"x" * 8192)

        with patch.object(self.qb, "remove_without_files", side_effect=detach):
            self.cycle(2)
        self.assertEqual(self.qb.removed, [self.value])
        self.assertTrue(self.files[2].exists())
        self.assertEqual(self.files[3].read_bytes(), b"x" * 8192)
        self.assertEqual(self.status(2)["state"], "blocked")
        self.reload()
        self.cycle()
        self.assertTrue(self.files[2].exists())
