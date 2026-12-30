import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from app.clients import Problem
from app.replacement import downloader
from app.state import Store
from app.subtitles import config, hardsubs, jobs, match, media, providers, storage
from app.subtitles.service import Subtitles

NAME = "Example.Show.S01E02.1080p.WEB-DL-GROUP"
HASH = "f"*40
SUB = "".join(f"{i}\n00:00:{i:02},000 --> 00:00:{i:02},850\n今天我们在这里见面\nSee you here\n\n"
              for i in range(1, 20)).encode()
ITEM = dict(site="assrt", id="12", group="test", title="Example Show", release=NAME+".ass",
            names=[], lang="简英")


class QB:
    base, user = "http://offline", "test"

    def __init__(self):
        self.row = dict(hash=HASH, name=NAME, tags="auto-subtitle", added_on=12345,
                        save_path="/downloads/tv", state="stalledUP", progress=1)
        self.entries = [dict(name=NAME+".mkv", priority=1, progress=1, index=0, size=6)]

    def find_many(self):
        return {HASH: self.row}

    def files(self, value):
        assert value == HASH
        return self.entries


class TestSubtitles(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.base = Path(root.name)
        self.video = self.base / "tv" / (NAME+".mkv")
        self.video.parent.mkdir()
        self.video.write_bytes(b"video!")
        self.side = self.video.with_suffix(".zh-CN.srt")
        self.store = Store(self.base/"data")
        self.store.save_config({"qb_url": "http://offline"})
        self.qb = QB()
        self.s = Subtitles(self.store, lambda cfg: self.qb, threading.RLock())
        self.s.providers.search = lambda *a: iter([dict(ITEM, release=NAME+".srt")])
        self.s.providers.download = lambda *a: SUB
        for p in (patch.dict(os.environ, COLA_SUBTITLE_QB_ROOT="/downloads", COLA_SUBTITLE_MEDIA_ROOT=str(self.base)),
                  patch.object(media, "inspect", return_value=(20, [], "")),
                  patch.object(hardsubs, "available", return_value=True),
                  patch.object(hardsubs, "detect", return_value=""),
                  patch.object(media, "reference", return_value=list(range(1, 20))),
                  patch.object(config.shutil, "which", return_value="ffprobe")):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = self.s.action("save", dict(enabled=True, external=True, sources=["assrt"], assrt="test-private"))
        self.assertNotIn("test-private", json.dumps(self.cfg))

    def queue(self):
        return self.s.enqueue(config.load(self.store))

    def task(self):
        return self.s.action("list", {})["tasks"][0]

    def test_auto_once_seeding_and_restart(self):
        self.assertEqual(1, self.queue())
        self.queue()
        self.assertTrue(self.s.work())
        self.assertEqual("saved", self.task()["state"], self.task())
        self.assertEqual(self.side.read_bytes(), SUB)
        self.assertEqual(self.video.read_bytes(), b"video!")
        self.assertEqual(self.qb.row["state"], "stalledUP")
        self.assertFalse(Subtitles(Store(self.store.root), lambda _: self.qb, self.s.lock).work())
        self.assertEqual(1, len(self.store.rows("SELECT * FROM subtitle_tasks")))

    def test_existing_no_download_and_explicit_replace_guard(self):
        self.side.write_bytes(SUB)
        self.queue()
        self.s.work()
        self.assertEqual(self.task()["state"], "exists")
        self.s.action("search", dict(task=1))
        self.s.work()
        c = self.task()["choices"][0]
        self.s.action("use", dict(task=1, choice=c["id"]))
        self.s.work()
        self.assertIn("已有同名", self.task()["message"])
        self.assertEqual(self.side.read_bytes(), SUB)

    def test_external_untagged_or_deselected(self):
        self.qb.row["tags"] = ""
        self.assertEqual(self.queue(), 0)
        self.qb.row["tags"] = "auto-subtitle"
        self.qb.entries[0]["priority"] = 0
        self.assertEqual(self.queue(), 0)
        self.qb.entries[0].update(priority=1, progress=.99)
        self.assertEqual(self.queue(), 0)
        self.qb.entries[0].update(progress=1)
        self.qb.row["state"] = "checkingUP"
        self.assertEqual(self.queue(), 0)

    def test_cancel_after_tag_removed(self):
        self.queue()
        self.qb.row["tags"] = ""
        self.s.work()
        self.assertEqual(self.task()["state"], "stale")
        self.assertFalse(self.side.exists())

    def test_no_reserved_overwrite(self):
        self.qb.entries.append(dict(index=4, name=self.side.name, priority=0, progress=0, size=len(SUB)))
        self.queue()
        self.s.work()
        self.assertIn("属于种子", self.task()["message"])
        self.assertFalse(self.side.exists())

    def test_retry_ignore_and_manual_selection(self):
        self.queue()
        with patch.object(self.s.providers, "search", return_value=[]):
            self.s.work()
        self.assertEqual(self.task()["state"], "missing")
        self.assertAlmostEqual(self.task()["due"]-time.time(), 7200, delta=10)
        self.s.action("ignore", {"task": 1})
        self.assertIsNone(self.task()["due"])
        self.s.action("search", {"task": 1, "keyword": "Example Show"})
        self.s.work()
        self.assertEqual(self.task()["state"], "review")
        self.s.action("use", {"task": 1, "choice": self.task()["choices"][0]["id"]})
        self.s.work()
        self.assertEqual(self.side.read_bytes(), SUB)
        self.side.write_bytes(b"mine")
        self.s.action("use", {"task": 1, "choice": self.task()["choices"][0]["id"]})
        self.s.work()
        self.assertEqual(self.side.read_bytes(), b"mine")

    def subscription(self):
        sid = self.store.add_sub(dict(media_id="a", title="Example Show"), 1, 1, [], "/downloads/tv")
        job = self.store.reserve(self.store.current(sid), dict(id=1, release_name=NAME), [2], HASH, "2")
        self.qb.row.update(tags="colafollow-"+"a"*32)
        proof = dict(hash=HASH, added=12345, tag=self.qb.row["tags"], downloader=downloader(self.qb))
        self.store.write("UPDATE jobs SET speed_json=?,name_checked=1,state='sent' WHERE id=?",
                         (json.dumps({"owner": proof}), job["id"]))
        self.assertEqual(self.queue(), 1)
        self.s.work()
        self.assertEqual(self.task()["state"], "saved", self.task())

    def test_migration_and_confirmed_cleanup(self):
        self.subscription()
        dest = self.base/"new"
        dest.mkdir()
        self.video.rename(dest/self.video.name)
        self.store.write("UPDATE jobs SET save_path='/downloads/new',actual_path='/downloads/new'")
        self.s.reconcile()
        self.assertFalse(self.side.exists())
        self.assertEqual((dest/self.side.name).read_bytes(), SUB)
        self.store.write("UPDATE jobs SET state='cleaned'")
        self.s.reconcile()
        self.assertFalse((dest/self.side.name).exists())

    def test_edited_subtitle_survives_cleanup(self):
        self.subscription()
        self.side.write_bytes(b"edited")
        self.store.write("UPDATE jobs SET state='cleaned'")
        self.s.reconcile()
        self.assertEqual(self.side.read_bytes(), b"edited")

    def test_replacement_and_pending_move(self):
        self.subscription()
        self.store.write("UPDATE jobs SET hash=?", ("a"*40,))
        self.s.reconcile()
        self.assertEqual(self.task()["state"], "stale")
        self.assertTrue(self.side.exists())

    def test_timeline_and_ambiguity(self):
        self.queue()
        with patch.object(media, "reference", return_value=[34, 35, 36, 37, 38, 39, 40, 41]):
            self.s.work()
        self.assertEqual(self.task()["state"], "review")
        self.assertFalse(self.side.exists())
        self.assertIn("偏移", media.compare(list(range(4, 92, 5)), list(range(2, 90, 5)))[1])
        v = match.metadata(NAME+".mkv", {})
        self.assertFalse(match.eligible(v, ITEM, "S01E01.srt"))
        self.assertFalse(match.eligible(v, dict(ITEM, release="Example Show S01E02.Extended.srt")))
        self.assertFalse(match.eligible(v, dict(ITEM, release="Example Show S02E02.srt")))

    def test_symlink_and_archive_traversal(self):
        (self.base/"out").symlink_to(self.video.parent)
        with self.assertRaises(OSError), storage.parent("/downloads/out/a.srt"):
            pass
        with self.assertRaises(Problem), storage.parent("/downloads/../outside/a.srt"):
            pass
        self.side.symlink_to(self.video)
        with self.assertRaises(Problem):
            with storage.parent("/downloads/tv/test.srt") as (fd, _):
                storage.publish(fd, self.side.name, SUB)
        self.assertEqual(self.video.read_bytes(), b"video!")

    def test_validation_and_redaction(self):
        for d in ({"tag": ""}, {"days": 0}, {"languages": []}, {"sources": ["evil"]}, {"formats": ["exe"]}):
            with self.assertRaises(Problem):
                self.s.action("save", d)
        with self.assertRaises(Problem):
            providers.fetch("assrt", "https://other.local/file", binary=True)
        self.assertIsNone(media.parse(SUB.decode().replace("今天我们在这里见面","日本語のテストが始まります").encode()))
        self.assertIsNone(media.parse(b"<html>error</html>"))

    def test_zero_duration_cue_does_not_discard_release(self):
        body = SUB.replace(b"01,850", b"01,000", 1)
        parsed = media.parse(body)
        self.assertEqual(parsed["data"], body)
        self.assertNotIn(1, parsed["starts"])
        self.assertIsNone(media.parse(SUB.replace(b"01,850", b"00,500", 1)))

    def test_short_movie_title_and_multi_episode_archive(self):
        v = match.metadata("Digger.2026.WEB.mkv", {})
        self.assertFalse(match.eligible(v, dict(ITEM, title="", release="Miss_Gold_Digger_R3TW.rar")))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name in ("../evil.srt", "/abs.srt", "S01E01.srt", "ambiguous.srt", "S01E02.srt", "bad.exe"):
                z.writestr(name, SUB)
        v = match.metadata(NAME+".mkv", {})
        members = list(match.matches(v, ITEM, buf.getvalue(), 20, [], config.DEFAULT))
        self.assertEqual([m["name"] for m in members], ["S01E02.srt"])
        self.assertEqual(members[0]["format"], "srt")

    def test_explicit_search_uses_keyword_and_site_and_requires_review(self):
        self.s.action("save", dict(sources=["subdl","assrt"], subdl="private"))
        self.s.action("scan", dict(jobs=["qb-"+HASH], force=True, site="assrt", keyword="Example Show"))
        with patch.object(self.s.providers, "search", return_value=[ITEM]) as search:
            self.assertTrue(self.s.work())
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[0], "assrt")
        self.assertEqual(search.call_args.args[-2:], ("Example Show", True))
        self.assertEqual(self.task()["state"], "review")
        self.assertFalse(self.side.exists())
        self.store.write("UPDATE subtitle_choices SET expires=0")
        with self.assertRaises(Problem):
            self.s.action("use", dict(task=1, choice=1))

    def test_movie_override_and_disabled_default(self):
        self.s.action("save", dict(movie=False, external=False))
        self.qb.row.update(tags="colafollow-test")
        now = time.time()
        self.store.write("""INSERT INTO manual_downloads(media_id,title,year,torrent_id,release_name,resolution,
              hash,save_path,downloader,tag,state,created,updated)
              VALUES('movie','Ocean','2026',1,'Ocean.2026.WEB','1080p',?,'/downloads/tv',?,
              'colafollow-test','sent',?,?)""", (HASH, downloader(self.qb), now, now))
        self.assertEqual(0, self.queue())
        self.store.write("INSERT INTO subtitle_meta(job,hash,enabled) VALUES('movie-1',?,1)", (HASH,))
        self.assertEqual(1, self.queue())
        self.assertEqual("movie-1", self.task()["job"])

    def test_pending_move_and_changed_mount(self):
        self.subscription()
        self.store.write("INSERT INTO subscription_moves VALUES(1,'/new','{}','moving',1,0,'')")
        self.s.action("search", dict(task=1))
        self.assertFalse(self.s.work())
        self.store.write("DELETE FROM subscription_moves")
        self.store.write("UPDATE jobs SET state='cleaned'")
        with patch.object(storage, "identity", return_value="different"):
            self.s.reconcile()
        self.assertEqual(self.side.read_bytes(), SUB)
        self.assertEqual(self.task()["state"], "stale")

    def test_notification_privacy_and_batch(self):
        self.store.write("INSERT INTO settings VALUES('wxpush',?)", (json.dumps(dict(enabled=True, hide_title=True)),))
        self.queue()
        self.s.work()
        self.s.action("use", dict(task=1, choice=self.task()["choices"][0]["id"]))
        self.s.work()
        notices = self.store.rows("SELECT content FROM notification_outbox")
        self.assertEqual(notices, [{"content": "视频\n视频"}])

    def test_marked_hardsub_requires_confirmation(self):
        self.qb.row["name"] += ".CHS-ENG"
        self.queue()
        with patch.object(self.s.providers, "search") as search:
            self.s.work()
        search.assert_not_called()
        self.assertEqual(self.task()["state"], "review")
