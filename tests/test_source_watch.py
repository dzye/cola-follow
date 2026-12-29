import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.clients import Problem
from app.server import Application, Store
from app.source_audit import read_manifest, check_files, protection, authorized_link, selection_risk
from app.source_clients import Candidate
from app.source_watch import Watches
from test_pack_meta import encode, file, hashes


def sample(*names):
    data = {b"name": b"Show.S01", b"private": 1, b"files": [file(n, 4) for n in names],
            **hashes(b"x" * 4 * len(names), 4)}
    return encode({b"announce": b"https://private.invalid/SECRET", b"info": data}), hashlib.sha1(encode(data)).hexdigest()


class WatchesTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.qb = Mock(side_effect=AssertionError("No downloader access"))
        self.app = Application(self.store, "offline", qb_factory=self.qb)
        self.w = self.app.watches
        self.p = self.app.sources
        self.p.settings.baseline = Path(root.name)/"empty"
        self.c = self.p.catalogs
        self.c.search = Mock(return_value=([Candidate("123", "Show S01E01 1080p", 3)], False))
        self.c.feed = Mock(return_value=({"old":"Show"},dict(count=1,ttl=60)))
        self.add = dict(op="add",minutes=300,kind="tv",query="Show",season=1,episodes="1",order=["bao","nova"])
        for site in ("bao", "nova"):
            feeds = {slot:"https://ptsbao.club/torrentrss.php?passkey=SECRET&slot=" + slot
                     for slot in ("bt","reader")} if site=="bao" else {}
            self.p.settings.credentials(dict(site=site, credential="SECRET", feeds=feeds))

    def tearDown(self):
        self.qb.assert_not_called()
        self.assertEqual(self.store.rows("SELECT * FROM jobs"),[])
        self.assertEqual(self.store.rows("SELECT * FROM manual_downloads"),[])
        self.assertNotIn("SECRET", json.dumps(self.w.status()))

    def test_restart_ttl_dedupe_and_timer(self):
        self.w.action(self.add)
        self.w.cycle(100)
        self.assertEqual(self.w.status()["feeds"][0]["fresh"],0)
        self.assertEqual(self.c.feed.call_args.args[1],"bt")
        self.assertEqual(self.c.search.call_count,1)
        self.w = Watches(self.p)
        self.w.cycle(3699)
        self.assertEqual(self.c.feed.call_count,1)
        self.c.feed.return_value=({"new":"Show S01E02","old":"Show"},dict(count=2,ttl=60))
        self.w.cycle(3700)
        w=self.w.status()["watches"][0]
        self.assertEqual(w["summary"]["reason"],"RSS")
        self.assertEqual(w["next_check"],18100)
        self.w.cycle(7300)
        self.assertEqual(self.c.search.call_count,2)
        self.w.cycle(18100)
        self.assertEqual(self.c.search.call_count,3)
        self.assertEqual(self.w.status()["watches"][0]["summary"]["reason"],"定时")

    def test_priority_after_lower_feed_and_pause(self):
        self.w.action(dict(self.add,order=["nova","bao"]))
        self.w.action(dict(self.add,query="Second"))
        self.w.cycle(1)
        self.assertEqual(self.c.feed.call_count,1)
        self.c.search.reset_mock()
        self.c.feed.return_value=({"new":"Show"},dict(count=1,ttl=60))
        self.w.cycle(3601)
        self.assertEqual(self.c.search.call_count,1)
        self.assertEqual(self.c.search.call_args.args[0],"nova")
        self.w.action({"op":"pause","id":1})
        self.w.action({"op":"remove","id":2})
        self.w.cycle(20000)
        self.assertEqual(self.c.search.call_count,1)
        self.w.action({"op":"resume","id":1})
        self.w.cycle(20001)
        self.assertEqual(self.c.search.call_count,2)

    def test_error_keeps_watermark_and_does_not_stop_periodic_search(self):
        self.w.action(self.add)
        self.w.cycle(1)
        self.c.feed.side_effect=Problem("连接失败")
        self.w.cycle(18001)
        self.assertEqual(self.c.search.call_count,2)
        self.assertEqual(self.w.status()["feeds"][0]["error"],"连接失败")
        self.c.feed.side_effect=None
        self.w.cycle(21601)
        self.assertEqual(self.w.status()["feeds"][0]["fresh"],0)

    def test_watch_follow(self):
        sub=self.store.add_sub(dict(media_id="work",title="Show",category="tv"),1,1,[],"/empty")
        self.store.write("INSERT INTO manual_episodes VALUES('work',1,2,'fake')")
        self.w.action(dict(self.add,subscription=str(sub),follow=True,episodes=""))
        self.w.cycle(100)
        r=self.w.status()["watches"][0]["summary"]
        self.assertEqual(r["missing"],[3])
        self.assertEqual(r["choices"][0]["episodes"],[1])
        self.store.write("UPDATE subscriptions SET active=0")
        self.w.cycle(20000)
        self.assertEqual(self.c.search.call_count,2)
        self.assertIn("暂停",self.w.status()["watches"][0]["summary"]["error"])

    def test_integrated_verified_selection_and_cache(self):
        raw,digest=sample("Show.S01E01.mkv")
        detail=json.dumps({"ret":0,"data":{"data":{"id":123,"hash":digest,"hr":0,"size":4,"numfiles":1,
                                      "download_url":"https://ptsbao.club/download.php?downhash=SECRET"}}})
        self.c.get=Mock(side_effect=[detail,raw])
        self.p.preview(self.add)
        self.c.get.assert_not_called()
        r=self.p.preview(self.add,verify=True)
        pick=r["choices"][0]
        self.assertEqual(pick["names"],["Show - S01E01.mkv"])
        self.assertTrue(pick["audit"]["matched"])
        self.assertTrue(pick["audit"]["protection"]["protected"])
        self.assertNotIn("SECRET",json.dumps(r))
        self.assertEqual(self.c.get.call_args.args[2],{})
        self.w.action(dict(self.add,verify=True))
        self.w.cycle(1)
        self.assertEqual(self.w.status()["watches"][0]["summary"]["choices"][0]["audit"]["hash"],digest)
        self.assertEqual(self.c.get.call_count,2)

    def test_bad_digest_falls_through(self):
        raw,digest=sample("Show.S01E01.mkv")
        def detail(site,expected):
            return json.dumps({"ret":0,"data":{"data":{"id":123,"hash":expected,
                "download_url":"https://"+site+"/download.php?downhash=SECRET"}}})
        self.c.get=Mock(side_effect=[detail("ptsbao.club","0"*40),raw,detail("pt.novahd.top",digest),raw])
        result=self.p.preview(self.add,verify=True)
        self.assertEqual(result["choices"][0]["site"],"nova")
        self.assertIn("Hash",str(result["steps"][0]["rejected"]))

    def test_torrent_structure_and_selection(self):
        for path in ["../x.mkv", "/hello.mkv", "link/./oops.mkv"]:
            with self.assertRaises(Problem):
                read_manifest(sample(path)[0],1)
        raw,_=sample("Sample/demo.mkv","video.r00")
        self.assertIn("正片",check_files(read_manifest(raw,1),"movie",[],set()))
        raw,_=sample("S01E01.mp4","S01E02.mp4")
        report=read_manifest(raw,1)
        report["protection"]=protection("dc")
        self.assertIn("保种",check_files(report,"tv",[1],{1,2}))
        self.assertIn("不一致",check_files(report,"tv",[1],{1,3}))
        for bad in (raw[:-1],raw.replace(b'privatei1e',b'privatei0e'),raw.replace(b'6:lengthi4e',b'6:lengthi8e')):
            with self.assertRaises(Problem):
                read_manifest(bad,1)
        single=encode({b"info":{b"name":b"Demo.mkv",b"private":1,b"length":4,**hashes(b"demo",4)}})
        self.assertEqual(read_manifest(single,1)["count"],1)

    def test_thresholds_are_not_clearance(self):
        report = {"files": [dict(size=10, role="视频", episode=1)], "size": 100}
        self.assertFalse(selection_risk("dc", report, [1])["threshold"])
        self.assertTrue(selection_risk("bp", report, [1])["threshold"])
        self.assertIsNone(selection_risk("nova", report, [1])["threshold"])
        self.assertTrue(protection("bao", 0)["protected"])
        self.assertTrue(protection("bp", 1)["protected"])

    def test_bad_anchor_does_not_lock_out_other_quality(self):
        raw, digest = sample("Show.S01E01.mkv")
        self.c.search.return_value = ([Candidate("123", "Show S01E01 2160p", 4),
                                       Candidate("124", "Show S01E01 1080p", 3)], False)
        def get(site, url, headers):
            if "detail" in url:
                rid = int(url.split("?")[0].split("/")[-1])
                return json.dumps(dict(ret=0,data=dict(data=dict(id=rid, hash=digest if rid==124 else "0"*40,
                   download_url="https://ptsbao.club/download.php?downhash=SECRET"))))
            return raw
        self.c.get = get
        r = self.p.preview(self.add, verify=True)
        self.assertEqual(r["choices"][0]["id"], "124")
        self.assertEqual(r["quality"], "1080p")

    def test_untrusted_links(self):
        for link in ["https://evil.invalid/download.php?downhash=x","/attendance.php","//localhost","http://ptsbao.club/download.php?downhash=x"]:
            with self.assertRaises(Problem):
                authorized_link("bao","42",link)
        with self.assertRaises(Problem):
            authorized_link("retro","42","/download.php?id=43")

    def test_extra_nexus_site(self):
        path=self.store.root/"sites.json"
        path.write_text(json.dumps([dict(id="example",domain="pt.example.org",adapter="nexusphp",
                                         label="Example",categories={"987":"tv"},seeding="测试规则")]))
        env=dict(os.environ,PTFLOW_SITE_DEFINITIONS=str(path),PTFLOW_SITES_FILE=str(self.p.settings.baseline))
        subprocess.run([sys.executable,"-B","-c","""
import tempfile
from app.source_clients import category
from app.source_audit import protection
from app.source_config import SourceSettings
from app.state import Store
with tempfile.TemporaryDirectory() as d:
    config=SourceSettings(Store(d)).public()
    assert 'example' in config['groups']['tv']
    assert 'example' not in config['plan']['enabled']
    assert category('example',{'category':987})=='tv'
    assert protection('example')['rule']=='测试规则'
"""],env=env,check=True)
