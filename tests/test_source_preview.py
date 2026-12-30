import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.clients import Problem
from app.server import Application, Store
from app.source_clients import Candidate, xml_channel
from app.source_config import PUBLIC, SITES, read_private, validate_feed


class SourceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.qb = Mock(side_effect=AssertionError("No qBittorrent access"))
        self.cola = Mock()
        self.app = Application(self.store, "test", site_factory=self.cola, qb_factory=self.qb)
        self.preview = self.app.sources
        self.clients = self.preview.catalogs
        self.file = Path(root.name) / "test.private.json"
        self.preview.settings.baseline = self.file
        self.file.write_text(json.dumps({"schema": 1, "sites": [
            dict(domain=host, auth=auth, credential="private-key-" + k, feeds={})
            for k, (_, host, auth) in SITES.items() if k != "cola"]}))
        self.file.chmod(0o600)
        self.data = dict(query="演示", kind="anime", season=1, year="2026", episodes="2,4,5",
                         order=["bao", "nova", "lemon"])

    def tearDown(self):
        self.qb.assert_not_called()
        self.cola.return_value.torrent.assert_not_called()
        self.assertEqual([], self.store.rows("SELECT id FROM jobs"))
        self.assertEqual([], self.store.rows("SELECT id FROM manual_downloads"))

    def action(self, action="preview", **kw):
        return self.app.action("/api/sources/" + action, kw)

    def run_search(self, **kw):
        return self.action(**{**self.data, **kw})

    def test_catalog_discovery_all_kinds_no_seed_gate_or_secrets(self):
        kinds = ["tv", "anime", "movie", "music", "documentary", "variety", "unknown", ""]
        rows = [Candidate(str(i), "演示 2026 1080p 中字", 0, kind=k, link="SECRET", digest="SECRET")
                for i, k in enumerate(kinds, 1)]
        rows += [rows[0], Candidate("99", "无关", 8), Candidate("100", "演示 720p", 4)]
        self.clients.search = Mock(return_value=(rows, True))
        result = self.action("search", query="演示", site="lemon", year="2026", resolution="1080p", subtitle="zh")
        self.assertEqual(kinds, [r["kind"] for r in result["items"]])
        self.assertTrue(result["more"])
        self.assertNotIn("SECRET", json.dumps(result))
        seeded = self.action("search", query="演示", site="lemon", seeded=True)
        self.assertEqual(["100"], [r["id"] for r in seeded["items"]])

    def test_discovery_uses_unrestricted_cola_and_digitalcore_empty_response(self):
        self.store.save_config(dict(api_key="offline"))
        self.cola.return_value.page.return_value = dict(items=[
            dict(media=dict(category=k, title="演示"), versions=[dict(id=i, release_name="Test")])
            for i,k in enumerate(["tv","anime","movie"], 1)], total_pages=1)
        result = self.action("search", query="演示", site="cola")
        self.assertEqual(["tv", "anime", "movie"], [r["kind"] for r in result["items"]])
        self.assertNotIn("category", self.cola.return_value.page.call_args.args[0])
        self.clients.get = Mock(return_value=b"")
        self.assertEqual(dict(items=[], more=False), self.action("search", query="演示", site="dc"))
        with self.assertRaises(Problem):
            self.action("search", query="演示", site="bp")

    def test_catalog_selection_pins_page_site_and_id_without_fallback(self):
        self.clients.search = Mock(return_value=([Candidate("1", "PRED-375", 9, kind="private"),
                                                 Candidate("2", "PRED-375", 2, kind="private")], True))
        data = dict(kind="private", query="PRED-375", order=["bp"], selection=dict(id="2",page=5))
        result = self.action(**data)
        self.assertEqual(["2"], [r["id"] for r in result["choices"]])
        self.assertEqual(5, self.clients.search.call_args.args[-1])
        self.clients.search.return_value = ([Candidate("1","PRED-375",9,kind="private")], True)
        self.assertFalse(self.action(**data)["choices"])
        self.assertEqual(2, self.clients.search.call_count)
        with self.assertRaises(Problem):
            self.action(**{**data, "order":["cola"]})

    def test_catalog_search_validates_activation_token_and_page(self):
        self.clients.search = Mock()
        self.store.write("INSERT INTO settings VALUES('source_plan',?)", (json.dumps(dict(
            enabled=["cola"], profiles={}, order=PUBLIC, revision=1)),))
        for site, page in [("bp", 1), ("cola", 1), ("unknown", 1), ("bp", False), ("bp", -1)]:
            with self.assertRaises(Problem):
                self.action("search", query="演示", site=site, page=page)
        self.clients.search.assert_not_called()

    @staticmethod
    def row(ep="01-04", seeds=2, res="2160p", **kw):
        return Candidate("42", "演示 2026 S01E" + ep + " " + res, seeds, **kw)

    def test_priority_per_episode_and_same_ids(self):
        self.clients.search = Mock(side_effect=[
            ([self.row("01-S01E04")], False), ([self.row("05")], False)])
        res = self.run_search()
        self.assertEqual([("bao",[2,4]),("nova",[5])], [(p["site"],p["episodes"]) for p in res["choices"]])
        self.assertEqual("演示 - S01E05", res["choices"][1]["names"][0])
        self.assertEqual(0, res["steps"][2]["pages"])
        self.assertEqual(2, self.clients.search.call_count)
        self.assertFalse(res["missing"])

    def test_first_site_stops_and_opt_in_compare(self):
        self.clients.search = Mock(return_value=([self.row("01-05")],False))
        self.assertEqual(1, len(self.run_search()["choices"]))
        self.clients.search.assert_called_once()
        r = self.run_search(compare=True)
        self.assertEqual(4, self.clients.search.call_count)
        self.assertEqual(1, len(r["choices"]))
        self.assertTrue(all(s["candidates"] for s in r["steps"]))

    def test_paging_filtering_and_failure(self):
        self.clients.search = Mock(side_effect=[
            Problem("访问受限"), ([self.row(seeds=0), Candidate("43","演示 2021 S01E02",3)],True),
            ([self.row("02",kind="tv"), Candidate("44","演示 2026 S01E02",2,kind="tv")],False),
            ([self.row("02",free=True)],False)])
        r = self.run_search(episodes="2",free=True)
        self.assertEqual("lemon", r["choices"][0]["site"])
        self.assertEqual(2, r["steps"][1]["pages"])
        self.assertIn("访问受限", r["steps"][0]["state"])
        self.assertIn("类型不同", r["steps"][1]["rejected"])

    def test_priority_survives_late_discovery_of_first_episode(self):
        self.clients.search = Mock(side_effect=[
            ([self.row("05")], False), ([self.row("01-05")], False)])
        r = self.run_search()
        self.assertEqual([("bao",[5]), ("nova",[2,4])], [(c["site"], c["episodes"]) for c in r["choices"]])
        self.assertEqual(2, self.clients.search.call_count)

    def test_no_cross_site_quality_drift(self):
        self.clients.search = Mock(side_effect=[
            ([self.row()],False), ([self.row("05",res="1080p")],False), ([],False)])
        result = self.run_search()
        self.assertEqual([5],result["missing"])
        self.assertEqual("2160p",result["quality"])

    def test_private_and_input_boundaries(self):
        for change in (dict(order=["bp"]), dict(kind="private",episodes=""),dict(order=["bao","bao"]),
                       dict(episodes="1-9999"),dict(episodes="1-0"),dict(order=[]),dict(quality="8k")):
            with self.assertRaises(Problem):
                self.run_search(**change)
        for url in ("http://ptsbao.club/torrentrss.php?x=1", "https://ptsbao.club.evil/torrentrss.php?x=1",
                    "https://ptsbao.club/attendance.php?x=1","https://ptsbao.club@localhost/torrentrss.php?x=1"):
            with self.assertRaises(Problem):
                validate_feed("bao","bt",url)
        with self.assertRaises(ValueError):
            xml_channel(b'<!DOCTYPE rss><rss><channel/></rss>')

    def test_file_protection_and_write_only_credentials(self):
        original = self.file.read_bytes()
        r = self.action("credentials",site="bao",credential="replacement-token",
                        feeds={"bt":"https://ptsbao.club/torrentrss.php?passkey=fake"})
        self.assertNotIn("token",json.dumps(r))
        self.assertNotIn("passkey=fake",json.dumps(r))
        self.assertEqual(original,self.file.read_bytes())
        path = self.preview.settings.overrides
        self.assertEqual(0o600,path.stat().st_mode & 0o777)
        self.assertEqual("replacement-token",read_private(path)["bao"]["credential"])
        self.action("credentials",site="bao",reset=True)
        self.assertNotIn("bao", read_private(path))
        self.file.chmod(0o644)
        with self.assertRaises(Problem):
            self.action("config")

    def test_plan_persistence_and_conflict(self):
        plan = self.action("config")["plan"]
        plan.update(order=list(reversed(PUBLIC)),enabled=["bao","lemon"],profiles={"tv":["nova","bao"]})
        self.action("save", **plan)
        with self.assertRaises(Problem):
            self.action("save", **plan)
        self.clients.search = Mock(return_value=([self.row("02")],False))
        r = self.action(kind="tv",query="演示",episodes="2")
        self.assertEqual("已停用",r["steps"][0]["state"])
        self.assertEqual("bao",r["choices"][0]["site"])
        self.assertFalse(self.store.config())

    def test_subscription_coverage_and_readonly(self):
        sid = self.store.add_sub({"title":"演示","media_id":"test","category":"anime","year":2026},
                                 1,2,["2160p"],"/demo")
        self.store.write("INSERT INTO manual_episodes VALUES('test',1,2,'test')")
        self.clients.search = Mock(return_value=([self.row("01-04")],False))
        r = self.action(subscription=str(sid),episodes="1,2,4",kind="tv")
        self.assertEqual([1,2],r["excluded"])
        self.assertEqual([4],r["choices"][0]["episodes"])
        self.assertEqual("",self.store.current(sid)["locked_resolution"])
        self.assertEqual(1,self.clients.search.call_count)

    def test_cola_fallback_with_no_downloader(self):
        self.store.save_config({"api_key":"legacy-secret"})
        self.cola.return_value.page.return_value = {"total_pages":1,"items":[
            {"media":{"title":"演示","category":"anime","year":2026},"versions":[
                {"id":42,"release_name":"demo","seeders":3,"resolution":"1080p",
                 "release_scope":{"season":"1","episodes":"2-5"}}]}]}
        r = self.run_search(order=["cola"])
        self.assertFalse(r["missing"])
        self.cola.assert_called_once_with("legacy-secret")
        self.assertNotIn("legacy-secret",json.dumps(self.action("config")))

    def test_nexus_raw_and_rss_redaction(self):
        rows = [{"name":"Demo 2026 S01E05 2160p","small_descr":"演示","id":9,"category":412,
                 "promotion_info":{"down_multiplier":0},"seeders":3,"download_url":"private-key-bao"}]
        self.clients.get = Mock(return_value=json.dumps({"ret":0,"data":{"data":rows,"meta":{"last_page":1}}}))
        r = self.run_search(order=["nova"],episodes="5",free=True)
        self.assertEqual("9",r["choices"][0]["id"])
        self.assertNotIn("private-key",json.dumps(r))
        self.assertNotIn("download",self.clients.get.call_args.args[1])
        self.clients.get = Mock(return_value=b'<rss><channel><ttl>60</ttl><item><link>private</link><enclosure/></item></channel></rss>')
        report = self.clients.rss("nova","bt","https://pt.novahd.top/torrentrss.php?x=y")
        self.assertEqual({"count":1,"ttl":60,"links":1,"attachments":1},report)

    def test_other_protocols(self):
        payload = b'<rss xmlns:t="urn:test"><channel><item><title>Demo</title><guid>/details.php?id=77</guid><t:attr name="seeders" value="5"/></item></channel></rss>'
        self.clients.get = Mock(return_value=payload)
        rows,_ = self.clients.search("retro","fake","Demo","anime",1,1)
        self.assertEqual(("77",5),(rows[0].rid,rows[0].seeds))
        self.clients.get.return_value = json.dumps({"data":[{"id":"10","attributes":{"name":"Demo","seeders":2}}],
                                                    "links":{"next":None}})
        r = self.action(kind="private",query="Demo")
        self.assertEqual("bp",r["choices"][0]["site"])
        self.assertIn("filter?name=Demo",self.clients.get.call_args.args[1])
        self.clients.get.return_value = json.dumps([{"id":4,"name":"Demo","seeders":2,"unrar":False}])
        r = self.action(kind="movie",query="Demo",order=["dc"])
        self.assertFalse(r["choices"])
