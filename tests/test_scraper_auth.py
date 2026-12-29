import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.clients import Problem
from app.scraper import auth, sync, work
from app.scraper.service import Scraper


class MediaLoginTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp).resolve()
        endpoint = "http://example.invalid:8005"
        self.enterContext(patch.dict(os.environ, XIEYIN_FNOS_API=endpoint, COLA_QB_ROOT="/movies",
                                     COLA_MEDIA_ROOT=str(self.root)))
        self.enterContext(patch.object(auth.media, "BASE", endpoint))
        self.app = Scraper(SimpleNamespace(root=self.root), threading.Lock())
        self.http = self.enterContext(patch.object(auth, "_compat"))
        self.library = self.enterContext(patch.object(auth.media.Client, "list", return_value=[
            {"guid":"libraryid","dir_list":["/movies/番剧"]}]))
        self.public = dict(Id="server", OperatingSystem="fnOS")
        self.me = {"Id":"user1"}
        self.result = dict(AccessToken="first-token",User=self.me)
        self.data = dict(username="abc",password="offline",remember=True)

    def login(self):
        self.http.side_effect=[self.public,self.result,self.me]
        self.app.action("authorize",self.data)
        self.http.reset_mock()

    def test_no_consent_no_network(self):
        with self.assertRaises(Problem):
            self.app.action("authorize",dict(self.data, remember=False))
        self.http.assert_not_called()

    def test_reuse_then_recover_once(self):
        self.login()
        self.http.side_effect=[self.public,self.me]
        self.assertEqual(self.app._client().token,"first-token")
        self.assertEqual(self.http.call_count,2)
        self.app.last=678
        self.http.side_effect=[self.public,auth.SignInRequired("expired"),
                               dict(self.result,AccessToken="renewed"),self.me]
        self.assertEqual(self.app._client().token,"renewed")
        self.assertEqual(self.app.last,678)
        self.assertEqual(self.app._stored()["token"],"renewed")
        self.assertEqual(sum(a.args[1]=="/Users/AuthenticateByName" for a in self.http.call_args_list),1)

    def test_outage_no_relogin(self):
        self.login()
        self.http.side_effect=[self.public,Problem("outage")]
        with self.assertRaises(Problem):
            self.app._client()
        self.assertEqual(self.http.call_count,2)
        self.assertTrue(self.app._authorized())

    def test_refuse_changed_server(self):
        self.login()
        self.http.side_effect=[dict(self.public,Id="different")]
        with self.assertRaises(auth.SignInRequired):
            self.app._client()
        self.assertEqual(self.http.call_count,1)
        self.assertFalse(self.app._authorized())

    def test_rejected_relogin_disables_schedule(self):
        self.login()
        self.app.config["enabled"]=True
        self.http.side_effect=[self.public,auth.SignInRequired("expired"),auth.SignInRequired("rejected")]
        with self.assertRaises(auth.SignInRequired):
            self.app._client()
        self.app.tick()
        self.assertEqual(self.http.call_count,3)
        self.assertFalse(self.app.config["enabled"])
        self.assertTrue(self.app._state()["blocked"])

    def test_read_only_match_and_multiple_versions(self):
        self.login()
        self.http.side_effect=[self.public,self.me]
        (self.root/"番剧").mkdir()
        (self.root/"番剧/test.mp4").write_bytes(b"movie")
        files = [dict(file_path="/movies/番剧/test.mp4")]
        with patch.object(sync,"_read",side_effect=[dict(list=[dict(guid="movie123")]),files]), \
                patch.object(auth.media.Client,"scan") as scan:
            self.app.action("start",dict(kind="match",folder="番剧",write=True))
            for _ in range(50):
                if not self.app.busy: break
                threading.Event().wait(.02)
            self.assertIn("完整路径唯一匹配 1 / 1",self.app.lines)
            scan.assert_not_called()
        files.append(dict(file_path="/movies/番剧/other.mp4"))
        with patch.object(sync,"_read",side_effect=[dict(list=[dict(guid="movie123")]),files]):
            self.assertFalse(sync.lookup(Mock(),"libraryid",["/movies/番剧/test.mp4"])["/movies/番剧/test.mp4"])

    def test_trial_never_publishes(self):
        from PIL import Image
        folder=self.root/"番剧"
        folder.mkdir()
        video=folder/"test.mp4"
        video.write_bytes(b"movie")
        os.utime(video,(1,1))
        def scrape(stage,workdir,opts,preview,emit,stop):
            self.assertFalse(preview)
            (stage/"test.nfo").write_text("<movie><title>Sample</title></movie>")
            Image.new("RGB",(40,60)).save(stage/"test-poster.jpg")
        with patch.object(work,"run_cli",side_effect=scrape),patch.object(work,"publish") as publish:
            self.app.action("start",dict(kind="trial",folder="番剧",write=True))
            for _ in range(100):
                if not self.app.busy: break
                threading.Event().wait(.02)
            self.assertIn("试刮通过",str(self.app.lines))
            publish.assert_not_called()
            self.assertEqual(list(folder.iterdir()),[video])
