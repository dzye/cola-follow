import json
import os
import socket
import tempfile
import unittest
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.cleanup_guard import media_path
from app.clients import Problem
from app.server import Application, Handler
from app.state import Store


class FolderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "media"
        (self.root / "电视剧" / "国产" / "第一季").mkdir(parents=True)
        (self.root / "Anime 4K").mkdir()
        (self.root / ".private").mkdir()
        (self.root / "sample.mkv").touch()
        self.app = Application(Store(base / "state"), "test")
        env = patch.dict(os.environ, COLA_BROWSE_ROOT=str(self.root),
                         COLA_BROWSE_QB_ROOT="/downloads/媒体", COLA_MEDIA_ROOT="", COLA_QB_ROOT="")
        env.start()
        self.addCleanup(env.stop)

    def browse(self, **data):
        return self.app.action("/api/folders", data)

    def set_start(self, path, root="/downloads/媒体"):
        return self.app.action("/api/folder-start", {"root": root, "path": path})

    def assert_rejected(self, path):
        for action in (self.browse, self.set_start):
            with self.assertRaises(Problem) as error:
                action(path=path)
            self.assertNotIn(str(self.root.parent), str(error.exception))

    def test_one_level_at_a_time_without_downloader_settings(self):
        listing = self.browse()
        self.assertEqual(listing["root"], "/downloads/媒体")
        self.assertCountEqual(listing["folders"], ["电视剧", "Anime 4K"])
        self.assertEqual(self.browse(path=""), listing)
        self.assertNotIn(str(self.root), str(listing))
        self.assertEqual(self.browse(path="电视剧")["folders"], ["国产"])
        self.assertEqual(self.browse(path="电视剧/国产")["folders"], ["第一季"])
        self.assertEqual(self.browse(path="Anime 4K")["folders"], [])

    def test_requires_explicit_browse_mapping_even_with_cleanup_configured(self):
        with patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root), COLA_QB_ROOT="/downloads"):
            for key in ("COLA_BROWSE_ROOT", "COLA_BROWSE_QB_ROOT"):
                for value in ("", "/", "relative"):
                    with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                        self.assert_rejected("")
        with patch.dict(os.environ, COLA_BROWSE_ROOT=str(self.root / "gone")):
            self.assert_rejected("")

    def test_browsing_does_not_enable_cleanup_or_disclose_mount(self):
        dashboard = self.app.dashboard()
        self.assertTrue(dashboard["folder_browsing"])
        self.assertFalse(dashboard["cleanup_ready"])
        self.assertNotIn(str(self.root), str(dashboard))
        with patch.dict(os.environ, COLA_BROWSE_ROOT=""):
            dashboard = self.app.dashboard()
            self.assertFalse(dashboard["folder_browsing"])
            self.assertEqual((dashboard["folder_root"], dashboard["folder_start"]), ("", ""))

    def test_browse_start_persists_without_changing_the_authorized_tree(self):
        listing = self.browse()
        self.assertEqual(self.app.dashboard()["folder_start"], "")
        result = self.set_start("电视剧/国产")
        self.assertEqual(result["folder_root"], listing["root"])
        self.assertEqual(result["folder_start"], "电视剧/国产")
        self.app = Application(Store(self.app.store.root), "test")
        with patch("app.folders._open_directory", side_effect=AssertionError("unexpected NAS lookup")):
            dashboard = self.app.dashboard()
        self.assertEqual(dashboard["folder_start"], "电视剧/国产")
        self.assertNotIn(str(self.root), str(dashboard))
        self.assertEqual(self.browse(), listing)
        self.assertEqual(self.browse(path="Anime 4K")["folders"], [])
        self.assertEqual(self.set_start("")["folder_start"], "")
        self.assertEqual(self.app.dashboard()["folder_start"], "")

    def test_start_is_bound_to_the_current_mapping(self):
        self.set_start("电视剧")
        with patch.dict(os.environ, COLA_BROWSE_ROOT=str(self.root / "电视剧")):
            self.assertEqual(self.app.dashboard()["folder_start"], "")
        with patch.dict(os.environ, COLA_BROWSE_QB_ROOT="/video library/"):
            dashboard = self.app.dashboard()
            self.assertEqual((dashboard["folder_root"], dashboard["folder_start"]), ("/video library", ""))
            with self.assertRaises(Problem):
                self.set_start("电视剧")
            self.set_start("Anime 4K", root="/video library")
            self.assertEqual(self.app.dashboard()["folder_start"], "Anime 4K")
        self.assertEqual(self.app.dashboard()["folder_start"], "")

    def test_rejects_implicit_reset_or_invalid_replacement(self):
        self.set_start("电视剧")
        for data in ({}, {"root": "/downloads/媒体"}, {"path": ""}, {"root": "/old", "path": ""},
                     {"root": "/downloads/媒体", "path": "../state"}):
            with self.subTest(data=data), self.assertRaises(Problem):
                self.app.action("/api/folder-start", data)
        self.assertEqual(self.app.dashboard()["folder_start"], "电视剧")

    def test_start_does_not_change_defaults_subscriptions_or_cleanup_scope(self):
        store = self.app.store
        old_path = "/downloads/媒体/电视剧"
        store.save_config({"save_path": old_path})
        store.add_directory("TV", old_path)
        store.add_sub({"media_id": "t", "title": "剧"}, 1, None, [], old_path + "/剧")
        with patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root / "电视剧"), COLA_QB_ROOT=old_path):
            before = self.app.dashboard()
            self.set_start("Anime 4K")
            after = self.app.dashboard()
            for key in ("settings", "directories", "subscriptions", "cleanup_ready"):
                self.assertEqual(before[key], after[key])
            self.assertEqual(media_path(old_path + "/剧"), self.root / "电视剧" / "剧")
            with self.assertRaises(Problem):
                media_path("/downloads/媒体/Anime 4K/剧")

    def test_rejects_invalid_or_hidden_paths(self):
        for path in (None, 1, [], ".", "..", "../state", "/电视剧", str(self.root), "电视剧/..",
                     "电视剧//国产", "电视剧/./国产", "电视剧/", "电视剧\\国产", "电视剧\x00",
                     ".private", "sample.mkv", "missing", "a" * 1025, "a\udcff"):
            with self.subTest(path=path):
                self.assert_rejected(path)

    def test_never_follows_symlinks(self):
        (self.root / "outside").symlink_to(self.root.parent)
        (self.root / "电视剧" / "inside").symlink_to(self.root / "电视剧")
        self.assertNotIn("outside", self.browse()["folders"])
        self.assertEqual(self.browse(path="电视剧")["folders"], ["国产"])
        for path in ("outside", "outside/state", "电视剧/inside/国产"):
            with self.subTest(path=path):
                self.assert_rejected(path)
        with patch.dict(os.environ, COLA_BROWSE_ROOT=str(self.root / "outside" / "media")):
            self.assert_rejected("")

    def test_unreadable_folder(self):
        restricted = self.root / "Anime 4K"
        restricted.chmod(0)
        self.addCleanup(restricted.chmod, 0o700)
        if os.access(restricted, os.R_OK):
            self.skipTest("Process can read mode-000 directories")
        self.assert_rejected(restricted.name)

    def test_http_requires_a_web_session(self):
        # Run the real HTTP handler without binding a port or starting the poller.
        def request(token, route="folders", data=None):
            body = json.dumps(data or {}).encode()
            client, server = socket.socketpair()
            with client, server:
                client.sendall((f"POST /api/{route} HTTP/1.0\r\nContent-Type: application/json\r\n"
                                f"X-Cola-Request: 1\r\nCookie: cola_session={token}\r\n"
                                f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
                Handler(server, ("127.0.0.1", 0), SimpleNamespace(application=self.app))
                with HTTPResponse(client) as response:
                    response.begin()
                    return response.status, json.loads(response.read())

        start = {"root": "/downloads/媒体", "path": "电视剧"}
        self.assertEqual(request("")[0], 401)
        self.assertEqual(request("", "folder-start", start)[0], 401)
        token, _ = self.app.new_session(60, 60)
        self.assertEqual(request(token), (200, self.browse()))
        self.assertEqual(request(token, "folder-start", start)[0], 200)
        self.app.logout(token)
        self.assertEqual(request(token)[0], 401)
        self.assertEqual(request(token, "folder-start", {**start, "path": ""})[0], 401)
        self.assertEqual(self.app.dashboard()["folder_start"], "电视剧")
