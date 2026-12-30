"""Multi-site movie requests use local test doubles. Never connect to a downloader."""
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.manual_downloads import MovieDownloads
from app.source_audit import read_manifest
from app.source_movie import movie_names
from app.state import Store

if __package__:
    from .test_pack_meta import encode, file, hashes, torrent
else:
    from test_pack_meta import encode, file, hashes, torrent


def selection(*paths, kind="movie", site="bao", title="例片", year="2026"):
    raw = torrent(*(file(p, 4) for p in paths), root=b"Media",
                  extra={b"private": 1, **hashes(b"data" * len(paths), 4)})
    audit = read_manifest(raw, 1)
    pick = dict(site=site, id="13", title="Test release", quality="1080p", audit=audit, canonical=title,
                year=year, kind=kind, names=movie_names(title, year, kind, audit))
    return pick, raw


def single(name, title="IPX-534", kind="private"):
    raw = encode({b"info": {b"name": name.encode(), b"length": 4, b"private": 1, **hashes(b"data", 4)}})
    audit = read_manifest(raw, 1)
    return dict(site="luna" if kind == "music" else "bp", id="13", title="Demo", quality="", audit=audit,
                canonical=title, year="", kind=kind, names=movie_names(title, "", kind, audit)), raw


class OfflineQB:
    base, user = "http://qb.invalid", "offline"

    def __init__(self):
        self.items, self.entries, self.events = {}, {}, []

    def directory_entries(self, path):
        return []

    def find(self, value):
        return self.items.get(value)

    def find_many(self, values=None):
        return {k: v for k, v in self.items.items() if not values or k in values}

    def files(self, value):
        return [dict(f) for f in self.entries[value]]

    def add(self, raw, path, *, tag, keep_seeding):
        audit = read_manifest(raw, 1)
        value = audit["hash"]
        self.events.append(("add", path, keep_seeding))
        self.items[value] = dict(hash=value, save_path=path, tags=tag, added_on=int(time.time()))
        self.entries[value] = [dict(index=i, name=f["path"], size=f["size"], priority=1)
                               for i, f in enumerate(reversed(audit["files"]))]

    def rename_file(self, value, old, new):
        self.events.append(("rename", old, new))
        next(f for f in self.entries[value] if f["name"] == old)["name"] = new


class MultiSiteMovieTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.qb = OfflineQB()
        self.config = dict(qb_url=self.qb.base, qb_user=self.qb.user)
        self.store.save_config(self.config)
        self.service = self.restart()

    def restart(self):
        return MovieDownloads(self.store, lambda _: self.qb, None)

    def submit(self, selection, path="/movie/test", **kw):
        return self.service.submit_source(self.config, *selection, path, **kw)

    def test_single_file_uses_final_stem_and_never_checks_parent_as_empty(self):
        pick, raw = single("original.mp4")
        pick["folder"] = "../forged"
        with patch.object(self.qb, "directory_entries", side_effect=lambda path: ["IPX-580-C.mp4"] if path == "/番剧" else []):
            result = self.submit((pick, raw), "/番剧")
        self.assertEqual("sent", result["state"])
        self.assertEqual([("add", "/番剧/IPX-534", True), ("rename", "original.mp4", "IPX-534.mp4")], self.qb.events)
        job, = self.store.rows("SELECT save_path,actual_path FROM manual_downloads")
        self.assertEqual(dict(save_path="/番剧/IPX-534", actual_path="/番剧/IPX-534"), job)

    def test_existing_single_folder_and_rooted_file_are_not_nested_twice(self):
        self.submit(single("IPX-534.mp4"), "/番剧/IPX-534/")
        self.submit(selection("one.mp4"), "/电影/目录种子")
        self.assertEqual(["/番剧/IPX-534", "/电影/目录种子"],
                         [e[1] for e in self.qb.events if e[0] == "add"])

    def test_single_music_track_keeps_selected_destination(self):
        self.submit(single("作品.flac", kind="music"), "/音乐/专辑")
        self.assertEqual([("add", "/音乐/专辑", True)], self.qb.events)

    def test_two_standalone_videos_are_isolated_before_first_write(self):
        self.submit(single("PRED-375.restored.mp4", title="PRED-375"), "/番剧")
        self.submit(single("IPX-580-C.mp4", title="IPX-580-C"), "/番剧")
        self.assertEqual(["/番剧/PRED-375", "/番剧/IPX-580-C"],
                         [e[1] for e in self.qb.events if e[0] == "add"])
        self.assertEqual([], self.store.rows("SELECT * FROM subscriptions"))

    def test_single_folder_collision_and_overlong_paths_do_not_fall_back_to_root(self):
        with patch.object(self.qb, "directory_entries", return_value=["old.nfo"]) as listing:
            with self.assertRaisesRegex(Problem, "已有文件"):
                self.submit(single("IPX-534.mp4"), "/番剧")
            listing.assert_called_once_with("/番剧/IPX-534")
        with self.assertRaises(Problem):
            self.submit(single("IPX-534.mp4"), ("/" + "a"*254)*4)
        self.assertFalse(self.qb.events)
        self.assertFalse(self.store.rows("SELECT * FROM manual_downloads"))

    def test_verified_movie_rename_preserves_original_and_sidecars(self):
        pick = selection("folder/movie.MKV", "cover.jpg", "sample.mp4", title="片:名?")
        result = self.submit(pick)
        self.assertEqual("sent", result["state"])
        self.assertEqual([("add", "/movie/test", True), ("rename", "folder/movie.MKV", "片_名_ (2026).MKV")],
                         self.qb.events)
        row, = self.store.rows("SELECT * FROM manual_downloads")
        self.assertEqual(("bao", "movie", 13), (row["source_site"], row["source_kind"], row["torrent_id"]))
        meta, = self.store.rows("SELECT * FROM subtitle_meta")
        self.assertEqual("folder/movie.MKV", json.loads(meta["originals"])["2"])
        for table in ("subscriptions", "jobs", "episodes", "cleanup_files"):
            self.assertFalse(self.store.rows("SELECT 1 FROM " + table))

    def test_reconcile_timeout_does_not_resubmit(self):
        with patch.object(self.qb, "find", return_value=None):
            result = self.submit(selection("movie.mkv", site="lemon"))
        self.assertEqual("pending", result["state"])
        self.store.write("UPDATE manual_downloads SET created=created-12")
        self.restart().reconcile()
        self.restart().reconcile()
        self.assertEqual(["add", "rename"], [e[0] for e in self.qb.events])

    def test_does_not_touch_foreign_or_modified_task_after_lost_reply(self):
        with patch.object(self.qb, "find", return_value=None):
            self.submit(selection("original.mp4"))
        self.store.write("UPDATE manual_downloads SET created=created-12")
        next(iter(self.qb.items.values()))["save_path"] = "/someone/else"
        self.restart().reconcile()
        self.assertEqual(["add"], [e[0] for e in self.qb.events])
        self.assertIn("未确认", self.store.rows("SELECT message FROM manual_downloads")[0]["message"])

    def test_duplicate_and_another_version(self):
        self.submit(selection("first.mkv"))
        with self.assertRaisesRegex(Problem, "相同资源"):
            self.submit(selection("first.mkv", site="nova"), "/elsewhere", another=True)
        other = selection("second.mp4", site="nova")
        self.assertTrue(self.submit(other, "/another")["confirm"])
        self.assertEqual("sent", self.submit(other, "/another", another=True)["state"])
        self.assertEqual(2, len(self.qb.items))

    def test_mismatch_and_preexisting_file_are_rejected(self):
        pick, raw = selection("test.mkv")
        for invalid in ((pick, selection("other.mkv")[1]), (dict(pick, names=["../video.mkv"]), raw)):
            with self.assertRaises(Problem):
                self.submit(invalid)
        with patch.object(self.qb, "directory_entries", return_value=["file"]), self.assertRaises(Problem):
            self.submit((pick, raw))
        with patch.object(self.qb, "directory_entries", return_value=None), self.assertRaises(Problem):
            self.submit((pick, raw))
        self.assertEqual([], self.qb.events)

    def test_conflict_with_other_download_before_add(self):
        value = "a" * 40
        self.qb.items[value] = dict(hash=value, save_path="/movie")
        self.qb.entries[value] = [dict(name="test/例片 (2026).mkv", size=5)]
        with self.assertRaisesRegex(Problem, "共用文件"):
            self.submit(selection("file.mkv"))
        self.assertFalse(self.qb.events)

    def test_rename_target_appears_after_add(self):
        with patch.object(self.qb, "directory_entries", side_effect=[[], ["例片 (2026).mkv"]]):
            result = self.submit(selection("file.mkv"))
        self.assertIn("未确认", result["message"])
        self.assertEqual(["add"], [e[0] for e in self.qb.events])

    def test_long_titles_preserve_year_extension_and_utf8(self):
        pick, _ = selection("demo.MP4", title="几" * 120)
        name, = pick["names"]
        self.assertLessEqual(len(name.encode()), 220)
        self.assertTrue(name.endswith(" (2026).MP4"))

    def test_unsupported_layouts_rejected(self):
        for files in (("a.mp4", "b.mp4"), ("BDMV/STREAM/1.m2ts",), ("a.mp4", "a.zh.srt"), ("sample.mp4",),
                      ("part1.rar",), ("test.mkv", "test.zh.srt"), ("old.mp4", "例片 (2026).mp4/poster.jpg")):
            with self.subTest(files=files), self.assertRaises(Problem):
                selection(*files)

    def test_albums_and_private_never_enable_notices_or_subtitles(self):
        album = selection("CD1/01.flac", "cover.jpg", "CD1/02.flac", kind="music", site="luna")
        self.assertEqual(["CD1/01.flac", "CD1/02.flac"], album[0]["names"])
        self.submit(album, "/album", notify=True, subtitle=True)
        self.assertEqual([("add", "/album", True)], self.qb.events)
        self.submit(selection("test.mp4", kind="private", site="bp", year=""), "/private", notify=True, subtitle=True)
        self.assertEqual(("rename", "test.mp4", "例片.mp4"), self.qb.events[-1])
        self.assertEqual([], self.store.rows("SELECT * FROM manual_downloads WHERE notify IS NOT 0"))
        self.assertEqual([], self.store.rows("SELECT * FROM subtitle_meta WHERE enabled IS NOT 0"))
