import hashlib
import json
import re
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib.parse import urlsplit

import test_foundation as base
from bep52_fixture import metadata

from cola2 import subscriptions
from cola2.connectors import Hub
from cola2.db import Database
from cola2.delivery import Sandbox
from cola2.legacy.clients import Problem
from cola2.legacy.metainfo import torrent_digest
from cola2.legacy.source_clients import Catalogs


def encode(x):
    if isinstance(x, int):
        return b"i" + str(x).encode() + b"e"
    if isinstance(x, list):
        return b"l" + b"".join(encode(v) for v in x) + b"e"
    if isinstance(x, dict):
        return (
            b"d" + b"".join(encode(k) + encode(v) for k, v in sorted(x.items())) + b"e"
        )
    return str(len(x)).encode() + b":" + x


def torrent(domain, ep=8, movie=False):
    return encode(
        {
            b"announce": ("https://" + domain + "/announce").encode(),
            b"info": {
                b"name": b"Harbor.2024.1080p.mkv"
                if movie
                else f"Harbor.S01E{ep:02d}.1080p.mkv".encode(),
                b"length": 12,
                b"piece length": 16384,
                b"pieces": b"x" * 20,
                b"private": 1,
            },
        }
    )


def config(key, priority=5):
    return dict(
        id=key,
        domain=key + ".example.org",
        adapter="nexusphp",
        category=402,
        kind="tv",
        label=key.title(),
        priority=priority,
        enabled=True,
        members=True,
        follow=True,
    )


class Migration(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin
    member = base.Foundation.member
    calls = base.Foundation.calls
    select = base.Foundation.select

    def connectors(self):
        self.hosts = []
        self.failed_sources = set()
        self.movie = False
        self.free = True
        self.downloads = 0
        self.hashes = {}
        self.task = None
        self.lost = False
        self.foreign = False
        self.episodes = [8]
        self.adds = 0
        self.hub = Hub(
            sites={
                k: dict(
                    domain=k + ".example.org",
                    adapter="nexusphp",
                    token="secret_" + k,
                    works={"8": "harbor", "9": "harbor"},
                )
                for k in ["blue", "green"]
            },
            downloader=dict(
                allow_add=True,
                qb_url="http://127.0.0.1:1",
                qb_user="",
                qb_pass="",
                instance="fake",
                directory="/isolated",
            ),
        )
        self.hub.qb.call = self.qb
        self.addCleanup(patch.stopall)
        patch.object(Catalogs, "get", side_effect=self.response).start()
        patch(
            "socket.create_connection",
            side_effect=AssertionError("unexpected external call"),
        ).start()

    def response(self, key, url, headers):
        parts = urlsplit(url)
        self.assertEqual(parts.hostname, key + ".example.org")
        self.hosts.append(key)
        if key in self.failed_sources:
            raise Problem("连接失败或超时")

        def row(ep):
            raw = torrent(
                "other.example.org" if self.foreign else parts.hostname, ep, self.movie
            )
            self.hashes[str(ep)] = torrent_digest(raw)
            return dict(
                id=ep,
                category=402,
                name="Harbor.2024.1080p"
                if self.movie
                else f"Harbor.S01E{ep:02d}.1080p",
                size=12,
                numfiles=1,
                hash=torrent_digest(raw),
                seeders=getattr(self, "seeders", 12),
                hr=0,
                promotion_info={"down_multiplier": 0 if self.free else 1},
            )

        if parts.path == "/download.php":
            self.downloads += 1
            return torrent(
                "other.example.org" if self.foreign else parts.hostname,
                int(parts.query.split("=")[-1]),
                self.movie,
            )
        self.assertEqual(headers["Authorization"], "Bearer secret_" + key)
        if "/detail/" in parts.path:
            ep = int(parts.path.split("/")[-1])
            data = dict(
                **row(ep),
                download_url=f"https://{parts.hostname}/download.php?downhash={ep}",
            )
        else:
            data = [row(ep) for ep in self.episodes]
        return json.dumps(
            {"ret": 0, "data": {"data": data, "meta": {"last_page": 1}}}
        ).encode()

    def qb(self, path, data=None, content_type=None):
        if path == "app/buildInfo":
            return b'{"libtorrent":"2.0.11"}'
        if path == "app/version":
            return b"v5.0.2"
        if path.startswith("torrents/info"):
            if self.task and self.task.get("hash") and self.task["hash"] not in path:
                return b"[]"
            return json.dumps([self.task] if self.task else []).encode()
        if path.startswith("torrents/files"):
            return json.dumps(
                [dict(index=0, name=self.filename, size=12, progress=0.35)]
            ).encode()
        if path == "torrents/add":
            self.adds += 1

            def field(s):
                return re.search(
                    'name="' + s + '"\r\n\r\n([^\\r]+)', data.decode(errors="replace")
                ).group(1)

            self.assertEqual(field("ratioLimit"), "-1")
            self.assertTrue(field("savepath").startswith("/isolated/"))
            ep = (
                8
                if self.movie
                else next(i for i in self.episodes if f"S01E{i:02d}".encode() in data)
            )
            self.filename = (
                "Harbor.2024.1080p.mkv"
                if self.movie
                else f"Harbor.S01E{ep:02d}.1080p.mkv"
            )
            self.task = dict(
                tags=field("tags"),
                save_path=field("savepath"),
                hash=self.hashes[str(ep)],
                state="downloading",
            )
            if self.lost:
                raise Problem("模拟回执丢失")
            return b"Ok."
        raise AssertionError(path)

    async def setup_sites(self, c):
        await self.admin(c)
        for k, n in [("blue", 2), ("green", 1)]:
            r = await c.post("admin/sites", json=config(k, n))
            self.assertEqual(r.status_code, 201, r.text)

    async def search(self, c, keys=("blue", "green")):
        r = await c.post(
            "searches",
            json={
                "query": "Harbor",
                "sites": list(keys),
                "revisions": dict.fromkeys(keys, 1),
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("secret_", r.text)
        self.assertNotIn("downhash", r.text)
        return r.json()

    async def verify(self, c, item):
        r = await c.post("resource-verifications", json={"work": item["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        return dict(episode=8, verificationId=r.json()["verificationId"])

    async def test_search_seed_counts(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            for self.seeders in (8, 0, None):
                result = await self.search(c, ["blue"])
                self.assertEqual(result["items"][0]["seeds"], self.seeders)
            self.assertEqual(self.downloads, 0)

    async def test_priority_partial_and_revocation(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            self.assertEqual(self.hosts, [])
            self.failed_sources.add("green")
            out = await self.search(c)
            self.assertEqual(self.hosts, ["green", "blue"])
            self.assertIn("error", out["sources"][0])
            self.assertEqual(out["items"][0]["label"], "Blue")
            self.assertEqual(out["items"][0]["episodeCount"], 1)
            self.assertNotIn("episodes", out["items"][0])
            self.assertNotIn("count", out["sources"][0])
            self.assertEqual(self.downloads, 0)
            self.assertNotIn("secret_", (await c.get("admin/sites")).text)
            prepared = await self.verify(c, out["items"][0])
            r = await c.patch(
                "admin/sites/blue",
                headers={"If-Match": "1"},
                json={"label": "Blue", "priority": 2, "enabled": False},
            )
            self.assertEqual(r.status_code, 200)
            r = await c.post(
                "me/deliveries",
                json=prepared,
                headers={"Idempotency-Key": "sample-key"},
            )
            self.assertEqual(r.status_code, 403)
            self.assertEqual(self.adds, 0)
            self.hosts.clear()
            r = await c.post(
                "searches",
                json={
                    "query": "Harbor",
                    "sites": ["green", "blue"],
                    "revisions": {"green": 1, "blue": 1},
                },
            )
            self.assertEqual(r.status_code, 403)
            self.assertFalse(self.hosts)

    async def test_cost_and_tracker_checks(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            item = (await self.search(c, ["blue"]))["items"][0]
            self.free = False
            self.assertEqual(
                (
                    await c.post("resource-verifications", json={"work": item["id"]})
                ).status_code,
                409,
            )
            self.assertEqual(self.downloads, 0)
            self.free = True
            self.foreign = True
            r = await c.post("resource-verifications", json={"work": item["id"]})
            self.assertEqual(r.status_code, 409)
            self.assertIn("Tracker", r.text)
            self.assertEqual(self.adds, 0)
            self.assertNotIn("green", self.hosts)

    async def test_protocol_receipt_and_follow(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            out = await self.search(c)
            self.assertEqual([i["site"] for i in out["items"]], ["green", "blue"])
            body = await self.verify(c, out["items"][0])
            self.lost = True
            r = await c.post(
                "me/subscriptions",
                json={**body, "multi": True},
                headers={"Idempotency-Key": "sample-key"},
            )
            self.assertEqual(r.json()["state"], "unknown", r.text)
            rid = r.json()["id"]
            tag = self.task["tags"]
            self.task["tags"] = "other"
            self.assertEqual(
                (await c.post("me/records/" + rid + "/reconcile")).json()["state"],
                "unknown",
            )
            self.task["tags"] = tag
            r = await c.post("me/records/" + rid + "/reconcile")
            self.assertEqual(r.json()["state"], "accepted")
            self.assertEqual(r.json()["progress"], 0.35)
            self.assertNotIn(self.task["hash"], r.text)
            self.assertEqual(self.adds, 1)
            self.episodes = [8, 9]
            self.failed_sources.add("green")
            self.lost = False
            sub = (await c.get("me/subscriptions")).json()["items"][0]
            r = await c.post(
                "me/subscriptions/" + sub["id"] + "/check", headers={"If-Match": "1"}
            )
            self.assertEqual(r.json()["added"], 1, r.text)
            self.assertEqual(self.adds, 2)
            self.assertEqual((await c.get("me/records")).json()["total"], 2)

    async def test_sub_lifecycle_and_isolation(self):
        async with base.service(self.root) as c:
            await self.admin(c)
            choice = await self.select(c)
            r = await c.post(
                "me/subscriptions",
                json={**choice, "automatic": True},
                headers={"Idempotency-Key": "test-auto"},
            )
            self.assertEqual(r.status_code, 200)
            sub = (await c.get("me/subscriptions")).json()["items"][0]
            url = "me/subscriptions/" + sub["id"]
            self.assertEqual(
                (await c.post(url + "/pause", headers={"If-Match": "1"})).status_code,
                200,
            )
            self.assertEqual(
                (await c.post(url + "/check", headers={"If-Match": "2"})).status_code,
                409,
            )
            self.assertEqual(
                (await c.post(url + "/resume", headers={"If-Match": "2"})).status_code,
                200,
            )
            store = Database(self.root)
            with store.transaction(True) as db:
                db.execute("UPDATE subscriptions SET due=0")
            subscriptions.tick(store, Hub(), Sandbox(self.root / "sandbox.sqlite3"))
            self.calls(5)
            self.assertEqual((await c.get("me/checks")).json()["total"], 1)
            await self.member(c)
            self.assertEqual((await c.get("me/checks")).json()["total"], 0)
            self.assertEqual(
                (await c.post(url + "/pause", headers={"If-Match": "3"})).status_code,
                404,
            )
            r = await c.post(
                "me/subscriptions",
                json=await self.select(c),
                headers={"Idempotency-Key": "test-auto"},
            )
            own = (await c.get("me/subscriptions")).json()["items"][0]
            ownurl = "me/subscriptions/" + own["id"]
            result = await c.post(ownurl + "/check", headers={"If-Match": "1"})
            self.assertEqual(result.json()["linked"], 4, result.text)
            self.assertEqual(
                (await c.delete(ownurl, headers={"If-Match": "1"})).status_code, 200
            )
            self.assertEqual((await c.get("me/subscriptions")).json()["total"], 0)
            self.assertEqual((await c.get("me/records")).json()["total"], 5)
            self.calls(5)

    async def test_stage9_upgrade(self):
        import cola2.db as schema

        with patch.object(schema, "MIGRATIONS", schema.MIGRATIONS[:2]):
            db = Database(self.root)
            db.start()
            with db.transaction(True) as conn:
                conn.execute(
                    "INSERT INTO users(id,username,display,role,status,created) VALUES('old','old','','member','disabled',1)"
                )
                conn.execute(
                    "INSERT INTO subscriptions VALUES('s','old','coast',1,8,1)"
                )
            db.close()
        async with base.service(self.root) as c:
            self.assertEqual((await c.get(base.BASE + "/healthz")).status_code, 200)
        with closing(sqlite3.connect(self.root / "cola2.sqlite3")) as conn:
            self.assertEqual(
                conn.execute("select id,status,due from subscriptions").fetchone(),
                ("s", "paused", None),
            )
            self.assertEqual(conn.execute("pragma integrity_check").fetchone()[0], "ok")

    async def test_cost_changed_after_preview(self):
        self.connectors()
        self.hub.sites["blue"].update(
            works={}, series={"Harbor.S01E{episode}.1080p": "harbor"}
        )
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            item = (await self.search(c, ["blue"]))["items"][0]
            body = await self.verify(c, item)
            self.free = False
            r = await c.post(
                "me/deliveries",
                json=body,
                headers={"Idempotency-Key": "test-cost-recheck"},
            )
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual((self.downloads, self.adds), (1, 0))

    async def test_search_types_configurable(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.admin(c)
            payload = dict(config("lemon"), domain="lemonhd.net", category=0)
            r = await c.post("admin/sites", json=payload)
            self.assertEqual(r.status_code, 201, r.text)
            path = "admin/sites/lemon"
            detail = (await c.get(path)).json()
            self.assertIn("movie", detail["availableKinds"])
            policy = dict(label="Lemon", priority=5)
            for bad in [["private"], ["movie", "movie"]]:
                r = await c.patch(
                    path, json=dict(policy, searchKinds=bad), headers={"If-Match": "1"}
                )
                self.assertEqual(r.status_code, 422, r.text)
            for rev, kinds in enumerate([["tv"], ["movie", "anime"], []], 1):
                r = await c.patch(
                    path,
                    json=dict(policy, searchKinds=kinds),
                    headers={"If-Match": str(rev)},
                )
                self.assertEqual(r.status_code, 200, r.text)
                site = next(
                    x
                    for x in (await c.get("sources")).json()["items"]
                    if x["id"] == "lemon"
                )
                self.assertEqual(set(site["supportedKinds"]), set(kinds))
                self.assertEqual(site["followKinds"], ["tv", "anime"])
                if "movie" not in kinds:
                    res = await c.post(
                        "searches",
                        json=dict(
                            query="Harbor",
                            kind="movie",
                            sites=["lemon"],
                            revisions={"lemon": rev + 1},
                        ),
                    )
                    self.assertEqual(res.status_code, 403, res.text)

    async def test_metered_once_only(self):
        self.connectors()
        self.free = False
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            r = await c.post(
                "searches",
                json=dict(
                    query="Harbor",
                    sites=["blue"],
                    revisions={"blue": 1},
                    freeOnly=False,
                ),
            )
            item = r.json()["items"][0]
            self.assertEqual(item["cost"], "正常计费")
            body = await self.verify(c, item)
            for path, code in [("subscriptions", 422), ("deliveries", 200)]:
                r = await c.post(
                    "me/" + path,
                    json=body,
                    headers={"Idempotency-Key": "metered-test-01"},
                )
                self.assertEqual(r.status_code, code, r.text)
            self.assertEqual(self.adds, 1)

    def audio_fixture(self, extra="test.cue"):
        self.connectors()
        self.movie = True
        self.hub.sites["blue"]["works"] = {}
        raw = encode(
            {
                b"announce": b"https://blue.example.org/announce",
                b"info": {
                    b"name": b"Test",
                    b"files": [
                        {b"path": [name], b"length": 6}
                        for name in (b"test.flac", extra.encode())
                    ],
                    b"piece length": 16384,
                    b"pieces": b"x" * 20,
                    b"private": 1,
                },
            }
        )

        def response(key, url, headers):
            data = self.response(key, url, headers)
            if "/download.php" in url:
                return raw
            data = json.loads(data)
            rows = data["data"]["data"]
            for row in rows if isinstance(rows, list) else [rows]:
                row.update(name="Harbor", numfiles=2, hash=torrent_digest(raw))
            return json.dumps(data).encode()

        Catalogs.get.side_effect = response
        files = [
            dict(index=i, name=name, size=6, progress=i)
            for i, name in enumerate(["test.flac", extra])
        ]
        self.hub.qb.files = lambda _: files
        patch("test_sources.torrent", return_value=raw).start()

    async def test_pure_v2(self):
        await self.check_bep52(False)

    async def test_hybrid(self):
        await self.check_bep52(True)

    async def check_bep52(self, hybrid):
        self.connectors()
        self.movie = True
        self.hub.sites["blue"]["works"] = {}
        raw = encode(metadata(hybrid))
        v2 = torrent_digest(raw, hashlib.sha256)
        v1 = torrent_digest(raw) if hybrid else ""

        def response(key, url, headers):
            data = self.response(key, url, headers)
            if "/download.php" in url:
                return raw
            data = json.loads(data)
            rows = data["data"]["data"]
            for row in rows if isinstance(rows, list) else [rows]:
                row.update(
                    name="Harbor",
                    size=49152 if hybrid else 54,
                    numfiles=6 if hybrid else 3,
                    hash=v1 or v2,
                )
            self.hashes["8"] = v2[:40]
            return json.dumps(data).encode()

        Catalogs.get.side_effect = response
        self.hub.qb.files = lambda _: [
            dict(index=i, name=n + ".flac", size=18, progress=0)
            for i, n in enumerate("abc")
        ]

        def call(path, *args, **kwargs):
            result = self.qb(path, *args, **kwargs)
            if path == "torrents/add":
                self.task.update(infohash_v1=v1, infohash_v2=v2)
            return result

        self.hub.qb.call = call
        async with base.service(self.root, hub=self.hub) as c:
            await self.admin(c)
            r = await c.post(
                "admin/sites", json=dict(config("blue"), kind="music", follow=False)
            )
            self.assertEqual(r.status_code, 201, r.text)
            query = dict(
                query="Harbor", kind="music", sites=["blue"], revisions={"blue": 1}
            )
            r = await c.post("searches", json=query)
            body = await self.verify(c, r.json()["items"][0])
            body["episode"] = 0
            r = await c.post(
                "me/deliveries",
                json=body,
                headers={"Idempotency-Key": "bep52-delivery"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"], "accepted", r.text)
            self.assertEqual(self.adds, 1)
            r = await c.post("searches", json=query)
            self.assertTrue(r.json()["items"][0]["hasRecord"])

    async def test_audio_booklet(self):
        await self.check_audio_bundle("booklet.PDF")

    async def test_audio_unknown_attachment(self):
        await self.check_audio_bundle("setup.exe", blocked=True)

    async def test_manual_audio_bundle(self):
        await self.check_audio_bundle("test.cue")

    async def check_audio_bundle(self, extra, blocked=False):
        self.audio_fixture(extra)
        async with base.service(self.root, hub=self.hub) as c:
            await self.admin(c)
            r = await c.post(
                "admin/sites", json=dict(config("blue"), kind="music", follow=False)
            )
            self.assertEqual(r.status_code, 201, r.text)
            r = await c.post(
                "searches",
                json=dict(
                    query="Harbor",
                    kind="music",
                    sites=["blue"],
                    revisions={"blue": 1},
                ),
            )
            item = r.json()["items"][0]
            self.assertFalse(item["reason"])
            if blocked:
                r = await c.post("resource-verifications", json={"work": item["id"]})
                self.assertEqual(r.status_code, 409, r.text)
                message = r.json()["message"]
                self.assertIn("第 2 个文件「setup.exe」", message)
                self.assertIn("不支持将 .exe 文件作为附件下载", message)
                self.assertIn("整包未提交给 qBittorrent", message)
                self.assertEqual(self.adds, 0)
                return
            body = await self.verify(c, item)
            body["episode"] = 0
            r = await c.post(
                "me/deliveries",
                json=body,
                headers={"Idempotency-Key": "audio-test-01"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"], "accepted", r.text)
            self.assertEqual(self.adds, 1)

    async def test_movie_once_only(self):
        self.connectors()
        self.movie = True
        async with base.service(self.root, hub=self.hub) as c:
            await self.admin(c)
            r = await c.post("admin/sites", json=dict(config("blue"), kind="movie"))
            self.assertEqual(r.status_code, 201, r.text)
            r = await c.post(
                "searches",
                json=dict(
                    query="Harbor", kind="movie", sites=["blue"], revisions={"blue": 1}
                ),
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["items"], r.text)
            body = await self.verify(c, r.json()["items"][0])
            body["episode"] = 0
            for path, code in [("subscriptions", 422), ("deliveries", 200)]:
                r = await c.post(
                    "me/" + path,
                    json=body,
                    headers={"Idempotency-Key": "movie-test-01"},
                )
                self.assertEqual(r.status_code, code, r.text)
            self.assertEqual(r.json()["state"], "accepted", r.text)
            self.assertEqual(self.adds, 1)
            self.assertEqual((await c.get("me/subscriptions")).json()["total"], 0)

    def test_catalog_readers(self):
        from types import SimpleNamespace

        row = dict(id=8, name="Harbor", seeders=3, release_name="Harbor")
        client = SimpleNamespace(
            page=lambda *args: dict(
                items=[dict(media={"category": "tv"}, versions=[row])], total_pages=1
            )
        )
        fixtures = {
            "cola": b"",
            "retro": b'<rss><channel><item><title>Harbor</title><guid>https://retro.example/view?id=8</guid><attr name="seeders" value="3"/></item></channel></rss>',
            "dc": json.dumps([row]).encode(),
            "bp": json.dumps(
                dict(data=[dict(id=8, attributes=row)], links={"next": None})
            ).encode(),
        }
        for key, raw in fixtures.items():
            with (
                self.subTest(adapter=key),
                patch.object(Catalogs, "get", return_value=raw),
            ):
                rows, more = Catalogs(lambda _: client).search(
                    key, "test", "Harbor", "tv", 1, 1
                )
                self.assertFalse(more)
                self.assertEqual(
                    [(r.rid, r.title, r.seeds) for r in rows], [("8", "Harbor", 3)]
                )

    async def test_ambiguous_qb_response_does_not_add(self):
        self.connectors()
        self.task = {"state": "downloading"}
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            body = await self.verify(c, (await self.search(c, ["blue"]))["items"][0])
            r = await c.post(
                "me/deliveries",
                json=body,
                headers={"Idempotency-Key": "unknown-task-01"},
            )
            self.assertEqual(r.json()["state"], "unknown", r.text)
            self.assertEqual(self.adds, 0)

    async def test_two_members_two_sites_one_qb_add(self):
        self.connectors()
        async with base.service(self.root, hub=self.hub) as c:
            await self.setup_sites(c)
            records = []
            for site in ["blue", "green"]:
                if site == "green":
                    await self.member(c)
                    self.assertEqual((await c.get("me/records")).json()["total"], 0)
                hit = (await self.search(c, [site]))["items"][0]
                self.assertFalse(hit["hasRecord"])
                body = await self.verify(c, hit)
                r = await c.post(
                    "me/subscriptions",
                    json=body,
                    headers={"Idempotency-Key": "same-episode"},
                )
                self.assertEqual(r.json()["state"], "accepted", r.text)
                records.append(r.json()["id"])
                self.assertTrue((await self.search(c, [site]))["items"][0]["hasRecord"])
                self.assertEqual((await c.get("me/records")).json()["total"], 1)
                self.assertEqual((await c.get("me/subscriptions")).json()["total"], 1)
            self.assertNotEqual(*records)
            self.assertEqual(
                (await c.post("me/records/" + records[0] + "/reconcile")).status_code,
                404,
            )
            self.assertEqual(self.adds, 1)

    async def test_wrapped_single_file(self):
        self.connectors()

        def wrapped(domain, ep, movie):
            return encode(
                {
                    b"announce": ("https://" + domain + "/announce").encode(),
                    b"info": {
                        b"name": b"Harbor.S01",
                        b"files": [{b"path": path, b"length": 12}],
                        b"piece length": 16384,
                        b"pieces": b"x" * 20,
                        b"private": 1,
                    },
                }
            )

        with patch(__name__ + ".torrent", wrapped):
            async with base.service(self.root, hub=self.hub) as c:
                await self.setup_sites(c)
                leaf = b"Harbor.S01E08.1080p.mkv"
                for path, version in [
                    ([b"nested", leaf], 5),
                    ([b"..", leaf], 5),
                    ([leaf], 4),
                    ([leaf], 5),
                ]:
                    self.hub.qb.logged_in = True
                    self.hub.qb.version = (version, 0)
                    item = (await self.search(c, ["blue"]))["items"][0]
                    if len(path) > 1 or version < 5:
                        r = await c.post(
                            "resource-verifications", json={"work": item["id"]}
                        )
                        self.assertEqual(r.status_code, 409, r.text)
                        self.assertEqual(self.adds, 0)
                    else:
                        body = await self.verify(c, item)
                        r = await c.post(
                            "me/deliveries",
                            json=body,
                            headers={"Idempotency-Key": "wrapped-single"},
                        )
                        self.assertEqual(r.json()["state"], "accepted", r.text)
                        self.assertEqual(self.adds, 1)
