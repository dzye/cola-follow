"""User-confirmed movie submissions, progress and history with offline adapters."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.metainfo import torrent_digest
from app.posters import load_poster
from app.server import Application
from app.state import Store

if __package__:
    from .test_pack_meta import file, hashes, torrent
    from .test_tracker import WORK, PATH, ReplacementDownloader, sample_torrent
    from .test_movies import group
else:
    from test_pack_meta import file, hashes, torrent
    from test_tracker import WORK, PATH, ReplacementDownloader, sample_torrent
    from test_movies import group


class Catalog:
    def __init__(self):
        self.issued = []
        self.groups = [group(i, size_bytes="12345", release_name=f"Demo {i}") for i in (1, 2)]
        self.changes = {}

    def page(self, params, number, size):
        return {"page": 1, "total_pages": 1, "items": deepcopy(self.groups)}

    def detail(self, tid):
        detail = self.groups[tid - 1]["versions"][0]
        return {**detail, "release_scope": None, "info_hash": sample_torrent(tid)[1], **self.changes}

    def torrent(self, tid):
        self.issued.append(tid)
        return sample_torrent(tid)[0]


class Downloader(ReplacementDownloader):
    def directory_entries(self, path):
        return []


class MovieSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.site, self.qb = Catalog(), Downloader()
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.store.save_config({"api_key": "offline", "qb_url": self.qb.base, "qb_user": self.qb.user})
        self.app = self.restart()
        self.request = dict(media_id="rc201", torrent_id=1, revision=2, save_path="/电影/Demo/1080p-1")
        self.app.action("/api/movies/search", {"query": "合成海岸"})
        self.versions()

    def restart(self):
        return Application(Store(self.store.root), "offline", lambda _: self.site, lambda _: self.qb)

    def versions(self):
        return self.app.action("/api/movies/versions", {"media_id": "rc201"})

    def submit(self, **changes):
        return self.app.action("/api/movies/download", {**self.request, **changes})

    def history(self, **options):
        return self.app.action("/api/dashboard", {"history": options})["history"]

    def test_download_and_hash_verification_never_reserve_episodes_or_track_new_versions(self):
        result = self.submit(title="fake", hash="fake", download_url="https://no.invalid")
        self.assertEqual(result["state"], "sent")
        self.assertEqual(self.qb.added, [(sample_torrent(1)[1], self.request["save_path"])])
        self.assertEqual(self.site.issued, [1])
        job, = self.history(source="manual")
        self.assertEqual(job["id"], result["id"])
        self.assertEqual((job["title"], job["year"], job["source"]), ("合成海岸", "2026", "manual"))
        self.assertIsNone(job["cleanup"])
        self.assertIsNone(job["subscription"])
        for key in ("hash", "tag", "downloader"):
            self.assertNotIn(key, job)
        for table in ("subscriptions", "jobs", "episodes", "cleanup_files", "cleanup_rules"):
            self.assertFalse(self.store.rows("SELECT 1 FROM " + table))
        self.assertTrue(self.versions()["items"][0]["downloaded"])
        self.assertEqual(len(self.restart().dashboard()["history"]), 1)

    def test_detail_must_still_match_the_selected_movie_and_grant_download(self):
        for key, value in dict(id=2, media_id="other", revision=3, status="pending", publication_stage="draft",
                               release_scope={"season": 1}, download_allowed=False, publication_sync="pending",
                               published_at=None, release_name="another", size_bytes="0", info_hash="bad").items():
            self.site.changes = {key: value}
            with self.subTest(key=key), self.assertRaises(Problem):
                self.submit()
        self.assertEqual(self.site.issued, [])
        self.assertFalse(self.qb.added)

    def test_custom_single_file_directory_and_shared_preset(self):
        self.store.add_directory("我的影库", "/媒体/电影")
        with patch.object(self.qb, "directory_entries", side_effect=lambda path: ["旧片"] if path == "/媒体/电影" else []):
            self.assertEqual("sent", self.submit(save_path="/媒体/电影")["state"])
        with patch.object(self.qb, "directory_entries", side_effect=lambda path: ["旧片"] if path == "/其他/新片" else []) as listing:
            self.assertEqual("sent", self.submit(torrent_id=2, save_path="/其他/新片", allow_another=True)["state"])
            listing.assert_called_once_with("/其他/新片/合成海岸 (2026)")
        self.assertEqual(["/媒体/电影/合成海岸 (2026)", "/其他/新片/合成海岸 (2026)"],
                         [path for _, path in self.qb.added])

    def test_occupied_single_movie_child_never_falls_back_to_parent(self):
        with patch.object(self.qb, "directory_entries", return_value=["existing.nfo"]) as listing:
            with self.assertRaisesRegex(Problem, "已有文件"):
                self.submit(save_path="/其他")
            listing.assert_called_once_with("/其他/合成海岸 (2026)")
        self.assertFalse(self.qb.added)
        self.assertFalse(self.history())

    def test_rooted_movie_checks_custom_directory_itself(self):
        raw = torrent(file("Feature.mkv", 4), root=b"Movie", extra=hashes(b"data", 4))
        self.site.changes["info_hash"] = torrent_digest(raw)
        with patch.object(self.site, "torrent", return_value=raw):
            with patch.object(self.qb, "directory_entries", return_value=["other.mkv"]) as listing:
                with self.assertRaisesRegex(Problem, "已有文件"):
                    self.submit(save_path="/电影/自定义")
                listing.assert_called_once_with("/电影/自定义")
            self.assertEqual("sent", self.submit(save_path="/电影/自定义")["state"])
        self.assertEqual([(torrent_digest(raw), "/电影/自定义")], self.qb.added)

    def test_reject_tampering_invalid_directory_and_offline_notification(self):
        for change in ({"torrent_id": True}, {"revision": 1}, {"media_id": "wrong"}, {"notify": True},
                       {"notify": 1}, {"allow_another": "yes"}, {"torrent_id": 300}, {"media_id": []},
                       *({"save_path": path} for path in ("/", "/a/../b", "/x/./y", "/a//b", "", "/a\\b", "/电影/" + "长"*86))):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.submit(**change)
        with patch.object(self.qb, "directory_entries", return_value=["existing.mkv"]), self.assertRaises(Problem):
            self.submit()
        with self.assertRaises(Problem):
            self.restart().action("/api/movies/download", self.request)
        self.assertFalse(self.site.issued)
        self.assertFalse(self.history())

    def test_wrong_downloaded_torrent_rejected_without_qb_add(self):
        with patch.object(self.site, "torrent", return_value=sample_torrent(2)[0]), self.assertRaises(Problem):
            self.submit()
        self.assertFalse(self.qb.added)
        self.assertFalse(self.history())

    def test_manual_qb_task_is_never_adopted_or_moved(self):
        value = sample_torrent(1)[1]
        original = {"hash": value, "tags": "user", "save_path": "/original", "state": "uploading"}
        self.qb.items[value] = original.copy()
        with self.assertRaisesRegex(Problem, "已有相同"):
            self.submit()
        self.assertEqual(self.qb.items[value], original)
        self.assertFalse(self.qb.events or self.site.issued or self.history())

    def test_duplicate_hash_blocked_other_version_requires_confirmation_and_different_path(self):
        self.submit()
        with self.assertRaises(Problem):
            self.submit(allow_another=True)
        with self.assertRaises(Problem):
            self.submit(torrent_id=2, allow_another=True)
        other = dict(torrent_id=2, save_path="/电影/Demo/1080p-2")
        self.assertTrue(self.submit(**other)["confirm"])
        self.assertEqual(self.site.issued, [1])
        self.assertEqual(self.submit(**other, allow_another=True)["state"], "sent")
        self.assertEqual(len(self.qb.items), 2)
        self.assertEqual(self.qb.events, [("add", sample_torrent(i)[1]) for i in (1, 2)])

    def test_concurrent_confirmations_only_post_once(self):
        wait = Barrier(2, timeout=5)
        select = self.app.movies.selection

        def together(mid, tid):
            result = select(mid, tid)
            wait.wait()
            return result

        def send(_):
            try:
                return self.submit()["state"]
            except Problem:
                return "duplicate"

        with patch.object(self.app.movies, "selection", side_effect=together), ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(send, range(2)), ["sent", "duplicate"])
        self.assertEqual(len(self.qb.added), 1)
        self.assertEqual(self.site.issued, [1])

    def test_timeout_after_accept_is_verified_no_repost(self):
        self.qb.lose_ack = True
        self.assertEqual(self.submit()["state"], "sent")
        self.restart().manual.reconcile()
        self.assertEqual(len(self.qb.added), 1)

    def test_pending_after_restart_reconciles_by_tag_not_hash_alone(self):
        with patch.object(self.qb, "find", return_value=None):
            self.assertEqual(self.submit()["state"], "pending")
        self.store.write("UPDATE manual_downloads SET created=1")
        self.qb.items[sample_torrent(1)[1]]["tags"] = "user"
        self.restart().manual.reconcile()
        self.assertEqual(self.history()[0]["state"], "failed")
        self.assertEqual(len(self.qb.added), 1)
        self.assertFalse(self.history()[0]["download"])

    def test_missing_ack_checks_downloader_and_only_user_can_retry(self):
        with patch.object(self.qb, "add", side_effect=Problem("network")):
            self.assertEqual(self.submit()["state"], "pending")
        self.store.write("UPDATE manual_downloads SET created=1")
        with patch.object(self.qb, "base", "http://other"):
            self.app.manual.reconcile()
            task, = self.history()
            self.assertTrue(task["other_downloader"])
            self.assertEqual(task["state"], "pending")
        self.app.manual.reconcile()
        self.assertEqual(self.history()[0]["state"], "failed")
        self.assertFalse(self.qb.added)
        self.assertEqual(self.submit()["state"], "sent")
        self.assertEqual(len(self.qb.added), 1)

    def test_mixed_history_pages_keep_sources_and_cleanup_rights_separate(self):
        sub = self.store.current(self.store.add_sub(WORK, 1, 1, [], PATH))
        for i in range(1, 12):
            self.store.reserve(sub, {"id": i, "release_name": "series"}, {i}, f"{i:040x}", str(i))
        self.submit()
        self.store.write("UPDATE jobs SET updated=1")
        mixed = self.history()
        self.assertEqual([job["id"] for job in mixed], ["movie-1", *range(11, 2, -1)])
        self.assertEqual([job["id"] for job in self.history(page=2)], [2, 1])
        self.assertIsNone(mixed[0]["cleanup"])
        self.assertEqual(self.history(query="S01E01")[0]["cleanup"]["subscription_id"], sub["id"])
        self.assertEqual(len(self.history(source="subscription", page_size=20)), 11)
        self.assertEqual(self.history(source="manual", query="测试剧"), [])
        self.assertEqual(self.history(query="2026")[0]["id"], "movie-1")
        with self.assertRaises(Problem):
            self.history(source="unknown")

    def test_progress_and_wechat_completion_use_specific_version(self):
        self.app.action("/api/notifications/save", dict(enabled=True, token="offline", events=["complete"],
                                                        url="http://wxpush:3939"))
        self.assertTrue(self.versions()["notify_available"])
        self.submit(notify=True)
        value, row = next(iter(self.qb.items.items()))
        row.update(state="uploading", progress=1)
        self.app.notifications.observe()
        self.app.notifications.observe()
        history = self.app.action("/api/notifications", {})["history"]
        self.assertEqual(len(history), 1)
        self.assertIn("合成海岸", history[0]["title"])
        notice, = self.store.rows("SELECT content FROM notification_outbox")
        self.assertIn("1080p · WEB-DL", notice["content"])
        self.assertNotIn("Demo", notice["content"])
        job, = self.history()
        self.assertTrue(job["completed"])
        self.assertNotIn(value, json.dumps(job))


class PosterTests(unittest.TestCase):
    def test_poster_only_loads_bound_raster_images_from_supported_hosts(self):
        with patch("app.posters.request.build_opener") as opener:
            for url in ("http://192.168.1.1/a.jpg", "https://www.colapt.com@evil.com/p.jpg",
                        "//127.0.0.1/test.png", "/downloads/1?sig=secret", "file:///local.jpg",
                        "https://image.tmdb.org/t/p/w500/abc.svg", "/a/../readme.txt"):
                self.assertIsNone(load_poster(url))
            opener.assert_not_called()
            picture = io.BytesIO(b"\xff\xd8\xfftest")
            picture.status = 200
            opener.return_value.open.return_value = picture
            self.assertEqual(load_poster("https://image.tmdb.org/t/p/original/123test.jpg"),
                             (b"\xff\xd8\xfftest", "image/jpeg"))
            self.assertEqual(opener.return_value.open.call_args.args[0], "https://image.tmdb.org/t/p/w342/123test.jpg")
            raw = io.BytesIO(b"<html>not an image</html>")
            raw.status = 200
            opener.return_value.open.return_value = raw
            self.assertIsNone(load_poster("/art/another.jpg"))
