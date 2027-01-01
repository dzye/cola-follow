import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import test_foundation as base

from cola2.legacy import rss_search
from cola2.legacy.clients import Problem
from cola2.legacy.source_clients import Candidate, Catalogs
from cola2.legacy.source_preview import evaluate, valid_release

KEY = "a" * 32


def feed(host, cat):
    return f"""<rss><channel><item>
    <title><![CDATA[[连续剧/TV-Series]Harbor S01E01 1080p[港湾][1 GB]]]></title>
    <category domain="https://{host}/torrents.php?cat={cat}">连续剧/TV-Series</category>
    <link>https://{host}/details.php?id=456</link>
    <enclosure length="1024" url="https://{host}/download.php?passkey={KEY}"/>
    <description>private {KEY}</description></item></channel></rss>""".encode()


class SearchFeeds(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin

    async def test_templates_encrypted_restart_and_search(self):
        async with base.service(self.root) as c:
            await self.admin(c)
            templates = (await c.get("admin/site-templates")).json()
            for key in rss_search.SOURCES:
                t = next(t for t in templates if t["id"] == key)
                self.assertTrue(t.pop("rssOnly"))
                body = dict(t, enabled=True, priority=9)
                invalid = await c.post(
                    "admin/sites", json=dict(body, follow=True, packs="full")
                )
                self.assertEqual(invalid.status_code, 422)
                r = await c.post("admin/sites", json=body)
                self.assertEqual(r.status_code, 201, r.text)
                r = await c.post(
                    "admin/connections/site:" + key,
                    json=dict(action="save", credential=KEY, confirm=True),
                    headers={"If-Match": "0"},
                )
                self.assertEqual(r.status_code, 200, r.text)
        async with base.service(self.root) as c:
            await c.post("sessions", json={"username": "Owner", "password": self.pw})
            sources = (await c.get("sources")).json()["items"]
            for key in rss_search.SOURCES:
                s = next(s for s in sources if s["id"] == key)
                self.assertEqual(
                    set(s["supportedKinds"]), {"tv", "movie", "anime", "music"}
                )
                self.assertTrue(s["ready"])
                self.assertTrue(s["rssOnly"])
                self.assertFalse(s["follow"] or s["delivery"])
                refused = await c.post(
                    "me/watches",
                    json=dict(query="Harbor", sites=[key], episodes=[1], verify=True),
                )
                self.assertEqual(refused.status_code, 422)
                self.assertIn("不支持种子核验", refused.json()["message"])
                if key == "c411":
                    raw = b"""<rss xmlns:torznab="urn:torznab"><channel><item>
                    <guid>0123456789abcdef0123456789abcdef01234567</guid>
                    <comments>https://c411.org/torrents/0123456789abcdef0123456789abcdef01234567</comments><title>Harbor S01E01 1080p</title>
                    <torznab:attr name="seeders" value="13"/><torznab:attr name="category" value="5000"/>
                    </item></channel></rss>"""
                else:
                    raw = feed(
                        rss_search.SOURCES[key][1], rss_search.SOURCES[key][3]["tv"]
                    )
                spec = dict(sites=[key], query="Harbor", revisions={key: s["revision"]})
                with patch.object(Catalogs, "get", return_value=raw) as get:
                    r = await c.post("searches", json=spec)
                    self.assertNotIn(KEY, r.text)
                    self.assertNotIn("download.php", r.text)
                    self.assertEqual(len(r.json()["items"]), 1, r.text)
                    hit = r.json()["items"][0]
                    self.assertEqual(hit["seeds"], 13 if key == "c411" else None)
                    self.assertIn("仅支持搜索", hit["reason"])
                    verified = await c.post(
                        "resource-verifications", json={"work": hit["id"]}
                    )
                    self.assertEqual(verified.status_code, 409)
                    get.assert_called_once()
                    _, url, headers = get.call_args.args
                    self.assertNotIn("Authorization", headers)
                    self.assertEqual(
                        urlsplit(url).path,
                        "/api" if key == "c411" else "/torrentrss.php",
                    )
                    self.assertIn([KEY], parse_qs(urlsplit(url).query).values())
                    free = await c.post("searches", json=dict(spec, freeOnly=True))
                    self.assertFalse(free.json()["items"])

    def test_seeders(self):
        site = dict(id="carpt", domain="carpt.net", adapter="nexusphp")
        for field, expected in [
            ("<seeders> 42 </seeders>", 42),
            ('<attr name="seeders" value="0"/>', 0),
            ("<peers>33</peers>", None),
            ("<seeds>-1</seeds>", None),
        ]:
            raw = feed("carpt.net", 402).replace(
                b"</item>", field.encode() + b"</item>"
            )
            with patch.object(Catalogs, "get", return_value=raw):
                rows, _ = rss_search.search(
                    Catalogs(None), site, KEY, "Harbor", "tv", 1
                )
                self.assertEqual(rows[0].seeds, expected)

    def test_only_c411_accepts_hex_ids(self):
        row = Candidate("aB12" * 10, "Harbor", 5)
        self.assertTrue(valid_release(row, rss_site="c411"))
        self.assertFalse(valid_release(row))
        self.assertFalse(valid_release(row, rss_site="carpt"))
        for bad in ["a" * 39, "g" * 40, "b" * 41]:
            row.rid = bad
            self.assertFalse(valid_release(row, rss_site="c411"))
        row.rid = "87"
        self.assertTrue(valid_release(row, rss_site="c411"))

    def test_mismatch_empty_and_unsafe_xml(self):
        s = dict(id="carpt", domain="carpt.net", adapter="nexusphp")
        self.assertFalse(rss_search.categories(dict(s, domain="other.org")))
        self.assertFalse(rss_search.categories(dict(s, adapter="torznab")))
        client = Catalogs(None)

        def search(page=1):
            return client.read(
                "carpt", lambda: rss_search.search(client, s, KEY, "港湾", "tv", page)
            )

        with patch.object(client, "get") as get:
            self.assertEqual(search(2), ([], False))
            get.assert_not_called()
            for raw in [
                b"Empty passkey",
                feed("evil.org", 402),
                feed("carpt.net", 403),
                b"<!DOCTYPE rss><rss><channel/></rss>",
            ]:
                get.return_value = raw
                with self.assertRaises(Problem):
                    search()
            get.return_value = b"<rss><channel/></rss>"
            self.assertEqual(search(), ([], False))
            get.return_value = feed("carpt.net", 402)
            row = search()[0][0]
            self.assertEqual(row.size, 1024)
            self.assertFalse(row.link)
            self.assertIn("做种", evaluate(row, "tv", "港湾", "", [], False))
