import json
import os
import socket
import tempfile
import unittest
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

    def assert_rejected(self, path):
        with self.assertRaises(Problem) as error:
            self.browse(path=path)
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
            self.assertFalse(self.app.dashboard()["folder_browsing"])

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
        def request(token):
            client, server = socket.socketpair()
            with client, server:
                client.sendall(("POST /api/folders HTTP/1.0\r\nContent-Type: application/json\r\n"
                                f"X-Cola-Request: 1\r\nCookie: cola_session={token}\r\n"
                                "Content-Length: 2\r\n\r\n{}").encode())
                Handler(server, ("127.0.0.1", 0), SimpleNamespace(application=self.app))
                with HTTPResponse(client) as response:
                    response.begin()
                    return response.status, json.loads(response.read())

        self.assertEqual(request("")[0], 401)
        token, _ = self.app.new_session(60, 60)
        self.assertEqual(request(token), (200, self.browse()))
        self.app.logout(token)
        self.assertEqual(request(token)[0], 401)
