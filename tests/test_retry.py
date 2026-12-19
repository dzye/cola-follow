import io
import json
import socket
import sqlite3
import ssl
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib import error

from app.clients import Cola, Problem, QB
from app.state import SCHEMA, Store


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.site = Cola("test-api-key")

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_search_retries_transient_network_failure_and_counts_requests(self, take, sleep):
        response = {"items": [], "page": 1, "total_pages": 0}
        effects = [error.URLError(TimeoutError("TLS handshake timed out")),
                   error.URLError(ConnectionResetError("connection reset")),
                   io.BytesIO(json.dumps(response).encode())]
        with patch.object(self.site.opener, "open", side_effect=effects) as opened:
            self.assertEqual(self.site.page({"view": "media", "q": "test"}, 1), response)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(take.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in opened.call_args_list))

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_torrent_download_retries_get_without_reissuing_link_or_leaking_key(self, _take, _sleep):
        signed = "https://www.colapt.com/downloads/signed-token?sig=secret"
        calls = []
        def respond(req, timeout):
            calls.append((req.get_method(), dict(req.header_items())))
            if req.get_method() == "POST":
                return io.BytesIO(json.dumps({"download_url": signed}).encode())
            if len(calls) == 2:
                raise error.URLError(TimeoutError("temporary handshake failure"))
            return io.BytesIO(b"d1:x1:ye")

        with patch.object(self.site.opener, "open", side_effect=respond):
            self.assertEqual(self.site.torrent(1), b"d1:x1:ye")
        self.assertEqual([item[0] for item in calls], ["POST", "GET", "GET"])
        self.assertIn("X-api-key", calls[0][1])
        self.assertTrue(all("X-api-key" not in headers for _, headers in calls[1:]))

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_post_is_not_retried_and_error_does_not_expose_secret(self, _take, sleep):
        with patch.object(self.site.opener, "open", side_effect=error.URLError(
                TimeoutError("sensitive signed-url and test-api-key"))) as opened:
            with self.assertRaises(Problem) as raised:
                self.site.call("/torrents/1/download-links", method="POST")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(raised.exception.code, "colapt_network")
        self.assertNotIn("signed-url", str(raised.exception))
        self.assertNotIn("test-api-key", str(raised.exception))

    @patch("app.clients.time.sleep")
    def test_qb_submit_is_not_retried_after_timeout(self, sleep):
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        qb.logged_in = True
        with patch.object(qb.opener, "open", side_effect=error.URLError(TimeoutError("timed out"))) as opened:
            with self.assertRaises(Problem):
                qb.add(b"torrent data", "/downloads")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_certificate_and_permanent_dns_errors_are_not_retried(self, _take, sleep):
        issues = (ssl.SSLCertVerificationError(1, "certificate invalid"),
                  socket.gaierror(socket.EAI_NONAME, "name not found"))
        for issue in issues:
            with self.subTest(issue=type(issue).__name__):
                with patch.object(self.site.opener, "open", side_effect=error.URLError(issue)) as opened:
                    with self.assertRaises(Problem) as raised:
                        self.site.page({"view": "media"}, 1)
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(raised.exception.code, "network")
        sleep.assert_not_called()

    def test_existing_subscription_and_pending_job_survive_database_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database = f"{directory}/cola.sqlite3"
            old_schema = SCHEMA.replace("    retry_count INTEGER NOT NULL DEFAULT 0,\n", "")
            with closing(sqlite3.connect(database)) as db:
                db.executescript(old_schema)
                db.execute("""INSERT INTO subscriptions
                    (id,media_id,title,media_json,season,start_ep,resolution,save_path,created)
                    VALUES(1,'series','Example','{}',2,1,'1080p','/downloads/Example',1)""")
                db.execute("""INSERT INTO jobs
                    (media_id,season,torrent_id,title,release_name,label,hash,save_path,created,updated)
                    VALUES('series',2,10,'Example','release','2','hash','/downloads/Example',1,1)""")
                db.commit()
            store = Store(directory)
            self.assertEqual(store.current(1)["title"], "Example")
            self.assertEqual(store.current(1)["retry_count"], 0)
            self.assertEqual(store.dashboard()["history"][0]["state"], "pending")

    def test_old_database_keeps_download_history_during_selection_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database = f"{directory}/cola.sqlite3"
            old = SCHEMA.replace("quality_warning TEXT NOT NULL DEFAULT '', preferred_group TEXT NOT NULL DEFAULT ''",
                                 "quality_warning TEXT NOT NULL DEFAULT ''")
            old = old.replace("    start_mode TEXT NOT NULL DEFAULT 'legacy',\n", "")
            old = old.replace("state TEXT NOT NULL DEFAULT 'pending', replacement_json TEXT NOT NULL DEFAULT '', selection_note TEXT NOT NULL DEFAULT '',\n    prepare_new INTEGER NOT NULL DEFAULT 0, name_checked INTEGER NOT NULL DEFAULT 0,",
                              "state TEXT NOT NULL DEFAULT 'pending',")
            old = old.replace("    speed_json TEXT NOT NULL DEFAULT '',\n", "")
            with closing(sqlite3.connect(database)) as db:
                db.executescript(old)
                self.assertNotIn("start_mode", [row[1] for row in db.execute("PRAGMA table_info(subscriptions)")])
                db.execute("""INSERT INTO subscriptions
                    (id,media_id,title,media_json,season,start_ep,resolution,save_path,created,active,locked_resolution)
                    VALUES(1,'series','Example','{}',2,1,'1080p','/downloads/Example',1,1,'1080p'),
                          (2,'paused','Paused','{}',1,13,'','/downloads/Paused',2,0,''),
                          (3,'pending','Pending','{}',1,NULL,'','/downloads/Pending',3,1,'')""")
                db.execute("""INSERT INTO jobs
                    (media_id,season,torrent_id,title,release_name,label,hash,save_path,created,updated,state)
                    VALUES('series',2,10,'Example','release','2','hash','/downloads/Example',1,1,'sent')""")
                db.execute("INSERT INTO episodes VALUES('series',2,2,1)")
                db.commit()
            store = Store(directory)
            self.assertEqual(
                [(s["start_mode"], s["start_ep"], s["active"], s["locked_resolution"])
                 for s in store.dashboard()["subscriptions"]],
                [("legacy", None, 1, ""), ("legacy", 13, 0, ""), ("legacy", 1, 1, "1080p")])
            self.assertEqual(store.current(1)["preferred_group"], "")
            self.assertEqual(store.covered(store.current(1)), {2})
            history = store.dashboard()["history"]
            self.assertEqual((history[0]["state"], history[0]["replacement_json"]), ("sent", ""))
            self.assertEqual(store.rows("SELECT speed_json FROM jobs")[0]["speed_json"], "")

    def test_video_rename_preserves_extension_and_refuses_shared_paths(self):
        one = "1"*40
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        current = [{"name": "Signal.S02E03.HHWEB.mkv"}]
        other_files = [{"name": "unrelated.mkv"}]
        def files(value):
            return current if value == one else other_files
        def rename(value, old, new):
            self.assertEqual(value, one)
            self.assertEqual(current[0]["name"], old)
            current[0]["name"] = new
        qb.files = files
        qb.find = lambda _: {"hash": one, "save_path": "/shows"}
        qb.all_for_cleanup = lambda: [qb.find(one), {"hash": "2"*40, "save_path": "/shows"}]
        qb.rename_file = rename
        self.assertEqual(qb.standardize_video(one, "第二个信号", 2, "3"), "")
        self.assertEqual(current[0]["name"], "第二个信号 - S02E03.mkv")
        current[0]["name"] = "Signal.S02E03.HHWEB.mkv"
        other_files[0]["name"] = "Signal.S02E03.HHWEB.mkv"
        self.assertIn("其他下载任务", qb.standardize_video(one, "第二个信号", 2, "3"))
        self.assertEqual(current[0]["name"], "Signal.S02E03.HHWEB.mkv")
        current[0]["name"] = other_files[0]["name"] = "第二个信号 - S02E03.mkv"
        self.assertIn("其他下载任务", qb.standardize_video(one, "第二个信号", 2, "3"))

    def test_video_rename_checks_both_names_across_nested_and_temporary_roots(self):
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        row = dict(hash="1"*40, save_path="/shows/Test", download_path="/incomplete/Test")
        other = dict(hash="2"*40, save_path="/shows")
        qb.find = lambda _: row
        qb.all_for_cleanup = lambda: [row, other]
        for changed in (dict(save_path="/shows"), dict(save_path="/elsewhere", download_path="/incomplete")):
            other.update(changed)
            for name in ("episode.mkv", "Test - S01E01.mkv"):
                qb.files = lambda value: [{"name": "episode.mkv" if value == row["hash"] else "Test/" + name}]
                with self.subTest(root=changed, name=name), patch.object(qb, "rename_file") as rename:
                    self.assertIn("其他下载任务", qb.standardize_video(row["hash"], "Test", 1, "1"))
                    rename.assert_not_called()

    def test_video_rename_rechecks_ownership_after_slow_file_lookups(self):
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        row = dict(hash="1"*40, save_path="/shows/Test", tags="our-tag")
        qb.files = lambda _: [{"name": "episode.mkv"}]
        qb.all_for_cleanup = lambda: [row]

        def verify(current):
            if current["tags"] != row["tags"]:
                raise Problem("ownership changed")

        with patch.object(qb, "find", side_effect=[row, {**row, "tags": ""}]), \
             patch.object(qb, "rename_file") as rename:
            self.assertTrue(qb.standardize_video(row["hash"], "Test", 1, "1", verify=verify))
            rename.assert_not_called()

    def test_video_rename_does_not_break_external_subtitles(self):
        one = "1"*40
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        qb.files = lambda _: [{"name": "episode.mp4"}, {"name": "episode.zh.srt"}]
        self.assertIn("外置字幕", qb.standardize_video(one, "剧名", 1, "1"))

    def test_multi_episode_video_names_keep_episode_numbers(self):
        one = "1"*40
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        files = [{"name": "pack/Test.S02E01-Group.mkv"}, {"name": "pack/Test.S02E02-Group.mkv"}]
        qb.files = lambda _: files
        qb.find = lambda _: {"hash": one, "save_path": "/shows"}
        qb.all_for_cleanup = lambda: [qb.find(one)]
        qb.rename_file = lambda _, old, new: next(item for item in files if item["name"] == old).update(name=new)
        self.assertEqual(qb.standardize_video(one, "第二个信号", 2, "1–2"), "")
        self.assertEqual([item["name"] for item in files], ["第二个信号 - S02E01.mkv", "第二个信号 - S02E02.mkv"])


if __name__ == "__main__":
    unittest.main()
