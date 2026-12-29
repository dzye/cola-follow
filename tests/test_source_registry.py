import json
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.clients import Problem
from app.server import Application, Store
from app.source_clients import public_connection
from app.source_config import DEFAULT
from app.seeding import site_for
from test_source_watch import sample


def example(**values):
    return {**dict(id="demo", domain="demo.example.org", label="新站", adapter="nexusphp",
                   categories={"412":"anime"}, minutes=40, kind="tv", partial=False, seeding="待核实"), **values}


class SiteAdmin(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.qb = Mock(side_effect=AssertionError)
        self.start()

    def start(self):
        self.app = Application(self.store, "offline", qb_factory=self.qb)
        self.p = self.app.sources
        self.p.settings.baseline = self.store.root / "empty"

    def tearDown(self):
        self.qb.assert_not_called()
        self.assertEqual([], self.store.rows("SELECT id FROM jobs"))
        self.assertNotIn("demo", DEFAULT.sites)

    def define(self, *items, revision=0, **extra):
        return self.p.action("define", dict(revision=revision, bundle=dict(schema=1, sites=list(items), **extra)))

    def test_live_registry_restart_watch_and_audit(self):
        result = self.define(example())
        self.assertNotIn("demo", result["plan"]["enabled"])
        self.assertIn("demo", result["groups"]["anime"])
        self.assertIn("demo", self.app.seeding.sites)
        self.assertEqual("demo", site_for("https://tracker.demo.example.org/announce", self.app.seeding.sites))
        self.assertIn("demo", [s["id"] for s in self.app.refill.status()["stations"]])
        self.assertNotIn("demo", self.app.refill.policy()["enabled"])
        with self.assertRaises(Problem):
            self.p.action("credentials", dict(site="demo", feeds={"bt":"https://ptsbao.club/torrentrss.php?x=y"}))
        data = self.p.action("credentials", dict(site="demo", credential="PRIVATE", feeds={
            "bt":"https://demo.example.org/torrentrss.php?key=PRIVATE"}))
        self.assertNotIn("PRIVATE", json.dumps(data))
        plan = data["plan"]
        plan["enabled"].append("demo")
        plan["profiles"]["anime"] = ["demo","bao"]
        self.p.action("save", plan)
        self.app.watches.action(dict(op="add", kind="anime", query="Show", episodes="1", inherit=True, verify=True))
        self.start()
        raw, digest = sample("Show.S01E01.mp4")
        def get(site, url, headers):
            self.assertEqual("demo", site)
            self.assertTrue(url.startswith("https://demo.example.org/"))
            if "torrentrss.php" in url:
                return b"<rss><channel><item><title>Show</title></item></channel></rss>"
            if "/download.php" in url:
                return raw
            self.assertEqual("Bearer PRIVATE", headers["Authorization"])
            row = dict(id=1, name="Show S01E01 1080p", seeders=8, category=412, hash=digest,
                       download_url="/download.php?downhash=PRIVATE")
            block = {"data":row} if "/detail/" in url else {"data":[row], "meta":{"last_page":1}}
            return json.dumps(dict(ret=0, data=block))
        self.p.catalogs.get = Mock(side_effect=get)
        self.app.watches.cycle(100)
        status = self.app.watches.status()
        self.assertNotIn("PRIVATE", json.dumps(status))
        self.assertEqual(2500, status["feeds"][0]["next_poll"])
        pick = status["watches"][0]["summary"]["choices"][0]
        self.assertEqual(("demo",digest,"待核实"), (pick["site"],pick["audit"]["hash"],pick["audit"]["protection"]["rule"]))
        self.assertEqual(4, self.p.catalogs.get.call_count)
        self.assertEqual(1, self.p.check(dict(site="demo",mode="torrent"))["torrent"]["count"])
        self.assertEqual(1, self.p.check(dict(site="demo",mode="rss"))["bt"]["count"])
        self.assertTrue(self.p.check(dict(site="demo",mode="checkin"))["checkin"]["message"].startswith("未适配"))
        self.assertNotIn("PRIVATE",json.dumps(self.store.rows("SELECT * FROM settings")))
        before = self.p.catalogs.get.call_count
        self.app.watches.cycle(1200)
        self.assertEqual(before, self.p.catalogs.get.call_count)
        result = self.define(example(categories={"412":"movie"}, minutes=15), revision=2)
        self.assertIn("demo", result["groups"]["movie"])
        self.assertNotIn("demo", result["groups"]["anime"])
        self.app.watches.cycle(1201)
        self.assertEqual(before+1, self.p.catalogs.get.call_count)

    def test_template_isolation_and_routing(self):
        result = self.define(*[example(id=k, domain=k+".example.org", adapter=k, kind=group, categories={})
                       for k,group in [("unit3d","private"), ("torznab","anime"), ("digitalcore","movie")]])
        self.assertNotIn("unit3d", result["plan"]["order"])
        self.assertIn("unit3d", result["groups"]["private"])
        for kind, order in (("private", ["torznab"]), ("tv", ["unit3d"])):
            with self.assertRaises(Problem):
                self.p.prepare(dict(kind=kind, order=order, query="Show"), result["plan"])
        for site, path, data in [
                ("unit3d","/api/torrents/filter",b'{"data":[],"links":{}}'),
                ("torznab","/torznab.php",b"<rss><channel/></rss>"),
                ("digitalcore","/api/v1/torrents",b"[]")]:
            self.p.catalogs.get = Mock(return_value=data)
            self.p.catalogs.search(site,"PRIVATE","Show","movie",1,1)
            self.assertTrue(self.p.catalogs.get.call_args.args[1].startswith("https://"+site+".example.org"+path+"?"))

    def test_atomic_import_immutable_and_conflict(self):
        before = self.p.settings.public()
        for bad in (dict(label="https://link"),dict(credential="private"),dict(id="bao"),dict(domain="ptsbao.club"),
                    dict(domain="x.local"),dict(domain="127.0.0.1"),dict(domain="demo.org:443"),
                    dict(domain="u@demo.org"),dict(adapter="colapt"),dict(minutes=14),dict(categories={})):
            with self.assertRaises(Problem):
                self.define(example(id="other",domain="other.example.org"), example(**bad))
            self.assertEqual(before,self.p.settings.public())
        self.define(example())
        for bad in (dict(domain="sub.example.org"), dict(adapter="unit3d",categories={})):
            with self.assertRaises(Problem):
                self.define(example(**bad),revision=1)
        with self.assertRaises(Problem):
            self.define(example(),revision=1,profiles={"tv":["bp"]})
        with self.assertRaises(Problem):
            self.define(example())
        self.assertEqual(1, self.p.settings.public()["plan"]["revision"])

    def test_custom_dns_checked_on_connection(self):
        self.define(example())
        with patch("socket.create_connection") as connect, patch("socket.getaddrinfo") as lookup:
            for ip in ("127.0.0.1", "::1", "192.168.50.36", "169.254.169.254", "224.0.0.1", "::ffff:7f00:1"):
                lookup.return_value = [(socket.AF_INET,1,6,"", (host,443)) for host in ("1.1.1.1",ip)]
                with self.assertRaisesRegex(Problem,"公网"):
                    self.p.catalogs.search("demo","PRIVATE","Show","anime",1,1)
                connect.assert_not_called()
            lookup.return_value = [(socket.AF_INET,1,6,"",("1.1.1.1",443))]
            public_connection(("pt.example.org",443),12,None)
            connect.assert_called_once_with(("1.1.1.1",443),12,None)
