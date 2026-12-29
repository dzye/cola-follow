import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.clients import Problem
from app.scraper import work, sync
from app.scraper.service import Scraper


class ScraperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "Movie"
        self.folder = self.media / "番剧"
        self.folder.mkdir(parents=True)
        self.video = self.folder / "TEST-123.mp4"
        self.video.write_bytes(b"unchanged")
        os.utime(self.video, (1, 1))
        self.enterContext(patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.media), COLA_QB_ROOT="/vol2/1000/Movie",
                                     XIEYIN_FNOS_API="http://example.invalid"))
        self.enterContext(patch.object(sync.media, "BASE", "http://example.invalid"))
        self.store = SimpleNamespace(root=self.root / "data")
        self.store.root.mkdir()
        self.app = Scraper(self.store, threading.Lock())
        self.action = self.app.action
        self.cfg = self.action("state", {})["settings"]

    def run_job(self, kind="jav", **kwargs):
        self.action("start", dict(kind=kind, folder="番剧", recursive=True, **kwargs))
        for _ in range(200):
            if not self.app.busy:
                return self.action("state", {})
            time.sleep(.025)
        self.fail("任务无法结束")

    def test_defaults_and_gate(self):
        self.assertEqual(self.cfg, dict(scan="番剧", interval=30, settle=10, enabled=False,
                                        translate=True, sync=True, images=True))
        with self.assertRaises(Problem):
            self.action("save", {**self.cfg, "enabled": True, "takeover": True})
        with self.assertRaises(Problem):
            self.run_job(write=True, confirm="WRITE")
        self.app.tick()
        self.assertFalse(self.app.busy)

    def test_account_verified_redacted_and_persisted(self):
        client = Mock()
        client.list.return_value = [{"guid":"1234567890", "dir_list":["/vol2/1000/Movie/番剧"]}]
        session = dict(username="offline-user", password="offline-secret", token="offline-token",
                       host=self.app.host, endpoint=self.app.endpoint)
        with patch.object(sync.media, "Client", return_value=client), patch(
                "app.scraper.auth.login", return_value=session):
            response = self.action("authorize", {**session, "remember":True})
        self.assertTrue(response["authorized"])
        self.assertNotIn("offline-token", json.dumps(response))
        self.assertEqual(self.app.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.store.root / ".scraper.key").stat().st_mode & 0o777, 0o600)
        for value in ("offline-user", "offline-secret", "offline-token"):
            self.assertNotIn(value, self.app.file.read_text()+json.dumps(response))
        self.assertEqual(Scraper(self.store, threading.Lock())._stored(),session)
        with patch("app.scraper.auth.logout"):
            self.assertFalse(self.action("forget", {})["authorized"])
        self.assertFalse(self.app.config["account"])

    def test_bad_folder(self):
        (self.media / "link").symlink_to(self.root)
        for name in ("..", "link", "/private", "#recycle", "../a", "番剧/..", "."):
            with self.assertRaises(Problem):
                self.action("browse", {"folder": name})

    def test_real_dry_run(self):
        for kind, marker in [("jav", "TEST-123"), ("tmdb", "待刮 1"), ("check", "缺 NFO")]:
            r = self.run_job(kind)
            self.assertEqual(r["status"], "预览完成", r)
            self.assertIn(marker, "\n".join(r["lines"]))
        self.assertEqual(list(self.folder.iterdir()), [self.video])

    def test_stable_period(self):
        os.utime(self.video)
        with patch.object(work, "run_cli") as run:
            self.assertIn("跳过未稳定目录", str(self.run_job()))
            run.assert_not_called()

    def test_takeover_interval_and_existing_nfo(self):
        self.video.with_suffix(".nfo").write_bytes(b"existing")
        self.app.config.update(token="offline-token",enabled=True)
        with patch.object(work, "run_cli") as run, patch.object(work.pack_cleanup, "_mounts",
                return_value=(None,self.media,self.media)):
            self.app.tick()
            for _ in range(50):
                if not self.app.busy:
                    break
                time.sleep(.02)
            first = self.app.last
            self.app.tick()
            self.assertEqual(self.app.last, first)
            self.assertEqual(self.app.status, "任务完成")
            run.assert_not_called()

    def test_publish_only_new_metadata(self):
        marker = self.root / "outside"
        marker.write_bytes(b"original")
        nfo = self.video.with_suffix(".nfo")
        nfo.symlink_to(marker)
        stage = self.root / "staged"
        stage.mkdir()
        (stage / nfo.name).write_text("<movie/>")
        (stage / "TEST-123-poster.jpg").write_bytes(b"\xff\xd8\xffimage")
        (stage / self.video.name).write_bytes(b"new")
        (stage / "bad.nfo").write_text("<movie/>")
        def publish():
            return work.publish(stage, self.folder, {self.video:work.snapshot(self.video)}, self.folder,
                                threading.Lock(), {}, self.root)
        self.assertEqual(publish(), 1)
        self.assertEqual(publish(), 0)
        self.assertEqual(marker.read_bytes(), b"original")
        self.assertEqual(self.video.read_bytes(), b"unchanged")
        self.assertFalse((self.folder / "bad.nfo").exists())

    def test_exact_path_sync_and_readback(self):
        client = Mock()
        client.list.return_value = [{"guid":"1234567890","dir_list":[str(self.folder)]}]
        client.get_edit_detail.side_effect = [{"title":"old", "rating":5}, {"title":"new"}]
        rows = [{"guid":"aaaaaaaa", "path":str(self.video)}, {"guid":"bbbbbbbb", "path":"/other/TEST-123.mp4"}]
        def read(client, path, body=None):
            if path == "/item/list":
                return {"list":[{"guid":r["guid"]} for r in rows]}
            return [{"file_path":r["path"]} for r in rows if path == "/media/itemfile/"+r["guid"]]
        with patch.object(sync, "_read", side_effect=read), patch.object(sync.time, "sleep"):
            sync.synchronize(client, self.folder, {str(self.video):(b"<movie><title>new</title></movie>",None)},
                             self.root, Mock(), threading.Event())
        client.save_edit_detail.assert_called_once_with({"item_guid":"aaaaaaaa", "title":"new", "rating":5})
        rows.append({"guid":"cccccccc", "path":str(self.video)})
        with patch.object(sync, "_read", side_effect=read):
            self.assertEqual(len(sync.lookup(client, "1234567890", [str(self.video)])[str(self.video)]),2)

    def test_video_type_and_directory_alias(self):
        path = str(self.video)
        def read(client, endpoint, body=None):
            if endpoint == "/item/list":
                self.assertEqual(body["tags"]["type"], ["Movie", "TV", "Video"])
                return {"total":2,"list":[{"guid":"movie001","type":"Video"},
                                          {"guid":"folder01","type":"Directory","path":path}]}
            self.assertEqual(endpoint, "/media/itemfile/movie001")
            return [{"file_path":path}]
        with patch.object(sync, "_read", side_effect=read):
            self.assertEqual(sync.lookup(Mock(),"libraryid",[path])[path],{"movie001"})

    def test_mixed_only_finished_missing_single_file(self):
        self.video.with_suffix(".nfo").write_bytes(b"existing")
        self.store.config = lambda: {}
        added = self.folder/"TEST-456.mp4"
        waiting = self.folder/"TEST-789.mp4"
        for v in (added,waiting):
            v.write_bytes(b"video")
            os.utime(v,(1,1))
        def task(v,pct):
            return dict(content_path="/vol2/1000/Movie/番剧/"+v.name, progress=pct, size=5,
                        amount_left=0, state="stalledUP", completion_on=1)
        def scrape(stage, *args):
            self.assertEqual([p.name for p in stage.iterdir()], [added.name])
            (stage/"TEST-456.nfo").write_bytes(b"<movie/>")
            for name in ("poster.jpg","folder.jpg","TEST-456-poster.jpg"):
                (stage/name).write_bytes(bytes.fromhex("ffd8ff") + b"image")
        with patch.object(work,"QB") as qb, patch.object(work,"run_cli",side_effect=scrape) as run, \
                patch.object(work.pack_cleanup,"_mounts",return_value=(None,self.media,self.media)):
            qb.return_value.all_for_cleanup.return_value=[task(added,1),task(waiting,.008)]
            self.app.config.update(token="test", enabled=True, sync=False)
            self.app.tick()
            for _ in range(100):
                if not self.app.busy: break
                time.sleep(.02)
            run.assert_called_once()
            self.assertEqual(self.app.status,"任务完成",list(self.app.lines))
            self.assertTrue(added.with_suffix(".nfo").exists())
            self.assertTrue((self.folder/"TEST-456-poster.jpg").exists())
            self.assertFalse(waiting.with_suffix(".nfo").exists())
            self.assertEqual(self.video.with_suffix(".nfo").read_bytes(),b"existing")
            self.assertFalse((self.folder/"poster.jpg").exists())
            self.assertFalse((self.folder/"folder.jpg").exists())
