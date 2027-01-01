import json
import time
import unittest
from unittest.mock import patch

import test_packs
from test_sources import torrent

from cola2 import anime_detail
from cola2.connectors import Hub
from cola2.legacy.clients import Problem
from cola2.legacy.metainfo import torrent_digest
from cola2.legacy.rss_search import SOURCES, checked_link
from cola2.legacy.source_clients import Catalogs
from cola2.sites import followable

TOKEN = "a" * 32


def fixture(key):
    label, domain, adapter, cats = SOURCES.get(
        key, ("RetroToon", "retrotoon.world", "torznab", {})
    )
    site = dict(
        id=key,
        label=label,
        domain=domain,
        adapter=adapter,
        kind="anime" if key == "retro" else "tv",
        category=cats.get("tv", 0) if adapter == "nexusphp" else 0,
        follow=True,
        packs="off",
        revision=1,
    )
    raw = torrent(domain)
    digest = torrent_digest(raw)
    if adapter == "nexusphp":
        auth = (
            "downhash=" + "a." * 65 if key == "carpt" else "id=87&amp;passkey=" + TOKEN
        )
        link = f"https://{domain}/download.php?{auth}"
        data = f"""<category domain="https://{domain}/torrents.php?cat={cats["anime"]}">Anime</category><link>https://{domain}/details.php?id=87</link><guid>{digest}</guid>"""
    else:
        link = (
            f"https://c411.org/api?t=get&amp;id={digest}&amp;apikey={TOKEN}"
            if key == "c411"
            else "https://www.retrotoon.world/download.php?id=87&amp;torrent_pass="
            + TOKEN
        )
        guid = (
            digest if key == "c411" else "https://www.retrotoon.world/details.php?id=87"
        )
        data = f"""<guid>{guid}</guid><size>12</size><attr name="category" value="5070"/><attr name="infohash" value="{digest}"/><attr name="hrexempt" value="1"/><attr name="seeders" value="5"/><attr name="downloadvolumefactor" value="0"/><attr name="tmdbid" value="42"/>"""
    xml = f"""<rss><channel><item><title>Harbor 2024 S01E08 1080p</title>{data}<enclosure url="{link}" length="12"/></item></channel></rss>""".encode()
    return site, xml, raw, dict(free=True, hr=0, seeds=5, hash=digest)


class Feeds(unittest.TestCase):
    def test_prepare_and_recheck(self):
        for key in (*SOURCES, "retro"):
            with self.subTest(key=key):
                site, xml, raw, info = fixture(key)
                self.assertTrue(followable(site, "anime"))
                self.assertFalse(followable(site, "tv"))
                hub = Hub(
                    sites={
                        key: dict(
                            token=TOKEN, domain=site["domain"], adapter=site["adapter"]
                        )
                    }
                )
                hub.qb = object()
                spec = dict(
                    query="Harbor",
                    quality="1080p",
                    kind="anime",
                    season=1,
                    freeOnly=True,
                    page=1,
                    _feed=True,
                    _series=dict(
                        names=["harbor"], work="anime:tmdb-42", year="2024", id=42
                    ),
                )
                with (
                    patch.object(
                        Catalogs, "get", side_effect=[xml, xml, raw, xml, xml]
                    ) as get,
                    patch("cola2.connectors.anime_receipt", return_value=info),
                ):
                    (pair,), _ = hub.lookup([site], spec, site)
                    hit, row = pair
                    self.assertFalse(hit["reason"], hit)
                    self.assertNotIn(TOKEN, json.dumps(hit))
                    self.assertFalse(
                        checked_link(site, row.rid, TOKEN, row.link + "&id=12")
                    )
                    self.assertFalse(
                        checked_link(
                            site,
                            row.rid,
                            TOKEN,
                            row.link.replace("https://", "https://other.org/"),
                        )
                    )
                    prepared, data = hub.prepare(
                        [site], site, dict(hit, spec=spec), automatic=True
                    )
                    self.assertEqual(data, raw)
                    hub.recheck([site], site, prepared)
                    self.assertEqual(get.call_count, 4)
                    get.side_effect = None
                    get.return_value = xml.replace(b'value="0"', b'value="1"')
                    info["hr"] = 1
                    with self.assertRaises(Problem):
                        hub.recheck([site], site, prepared)
                    self.assertEqual(get.call_count, 5)

    def test_manual_tv_feed(self):
        for key in SOURCES:
            with self.subTest(key=key):
                site, xml, raw, _ = fixture(key)
                cats = SOURCES[key][3]
                xml = xml.replace(
                    b"cat=" + str(cats["anime"]).encode(),
                    b"cat=" + str(cats["tv"]).encode(),
                ).replace(b'category" value="5070"', b'category" value="5000"')
                site["follow"] = False
                hub = Hub(
                    sites={
                        key: dict(
                            token=TOKEN, domain=site["domain"], adapter=site["adapter"]
                        )
                    }
                )
                hub.qb = object()
                spec = dict(
                    query="Harbor",
                    quality="",
                    kind="tv",
                    season=1,
                    freeOnly=False,
                    page=1,
                    _manual=True,
                )
                with patch.object(Catalogs, "get", side_effect=[xml, xml, raw, xml]):
                    (pair,), _ = hub.lookup([site], spec, site)
                    hit = dict(pair[0], spec=spec)
                    self.assertTrue(hit["onceOnly"])
                    self.assertNotIn(TOKEN, json.dumps(hit))
                    with self.assertRaises(Problem):
                        hub.prepare([site], site, hit, automatic=True)
                    prepared, data = hub.prepare([site], site, hit)
                    self.assertEqual(data, raw)
                    hub.recheck([site], site, prepared)

    def test_no_assumed_exemption(self):
        page = (
            """<a href="logout.php"></a><h1 id="top">免H&amp;R<font class="free" >免费</font></h1>Hash码: """
            + "a" * 40
            + " 8个做种者"
        )
        self.assertNotEqual(anime_detail.parse("carpt", page)["hr"], 0)
        self.assertIsNone(
            anime_detail.parse("btschool", page.replace("免H&amp;R", ""))["hr"]
        )
        self.assertIsNone(anime_detail.parse("c411", "login")["hr"])
        with self.assertRaises(ValueError):
            anime_detail.parse("carpt", "login")


class Pinned(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_packs.Packs.asyncSetUp
    admin = test_packs.Packs.admin
    response = test_packs.Packs.response
    qb = None
    check = test_packs.Packs.check

    async def test_saved_and_exclusive(self):
        self.ts = int(time.time())
        site, xml, raw, info = fixture("carpt")
        del site["revision"]
        self.hub.sites["carpt"] = dict(
            domain="carpt.net", adapter="nexusphp", token=TOKEN
        )
        r = await self.c.post("admin/sites", json=dict(site, priority=10, enabled=True))
        self.assertEqual(r.status_code, 201, r.text)
        self.hub.media["tmdb"] = "fixture"
        with patch.object(
            self.hub.library,
            "lookup",
            return_value=[
                dict(
                    id=42,
                    type="tv",
                    title="Harbor",
                    original="",
                    date="2024-01-01",
                    poster="",
                )
            ],
        ):
            hit = await self.c.post("me/series/search", json=dict(query="Harbor"))
            body = dict(candidate=hit.json()[0]["candidate"], kind="anime")
            for sources, code in [
                ({"carpt": 1, "unavailable": 1}, 409),
                ({}, 422),
                ({"carpt": 2}, 409),
                ({"carpt": 1}, 201),
            ]:
                r = await self.c.post("me/series", json=dict(body, sources=sources))
                self.assertEqual(r.status_code, code, r.text)
            self.path = "me/subscriptions/" + r.json()["id"]
            policy = (await self.c.get(self.path)).json()
            self.assertEqual(policy["sourceMode"], "custom")
            self.assertEqual(policy["sources"], ["carpt"])
            self.fake.media[info["hash"]] = (
                "carpt",
                [dict(name="Harbor.S01E08.1080p.mkv", size=12)],
            )

            def fetch(key, url, headers):
                self.assertEqual(key, "carpt")
                return raw if "/download.php" in url else xml

            with (
                patch.object(Catalogs, "get", side_effect=fetch),
                patch("cola2.connectors.anime_receipt", return_value=info) as receipt,
            ):
                info["hr"] = 1
                self.assertEqual((await self.check(0))["added"], 0)
                self.assertFalse(self.fake.tasks)
                info["hr"] = 0
                result = await self.check(130)
                self.assertEqual(result["added"], 1, result)
                self.assertEqual(len(self.fake.tasks), 1)
                receipt.reset_mock()
                self.assertEqual((await self.check(260))["added"], 0)
                receipt.assert_not_called()
