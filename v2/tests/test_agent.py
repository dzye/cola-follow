import json
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import test_foundation as base
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


@asynccontextmanager
async def mcp(app, raw):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer " + raw},
        trust_env=False,
    ) as c:
        async with streamable_http_client("http://127.0.0.1/mcp", http_client=c) as (
            read,
            write,
            _,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


class Agent(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def sandbox(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pw = secrets.token_urlsafe(26)
        async with base.service(self.root) as self.c:
            self.app = self.c._transport.app
            await base.Foundation.admin(self, self.c)
            self.reader = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url=base.BASE + "/api/v2/",
                headers=base.HEADERS,
            )
            self.addAsyncCleanup(self.reader.aclose)
            self.reader.cookies.update(self.c.cookies)
            await base.Foundation.member(self, self.reader)

            yield

    async def issue(self, c, write=False, site="demo"):
        r = await c.post(
            "me/agent",
            json=dict(name="lab", site=site, password=self.pw, writable=write),
        )
        self.assertEqual(r.status_code, 201)
        return r.json()

    async def test_protocol(self):
        async with self.sandbox():
            await self.protocol()

    async def protocol(self):
        a = await self.issue(self.c, True)
        b = await self.issue(self.reader, True)
        ro = await self.issue(self.c)
        async with mcp(self.app, a["token"]) as s:
            self.assertEqual(
                {t.name for t in (await s.list_tools()).tools},
                set(
                    "search_series list_directories list_subscriptions create_subscription pause_subscription resume_subscription".split()
                ),
            )
            res = await s.call_tool("search_series", {"query": "远岸"})
            self.assertFalse(res.isError, str(res))
            mid = res.structuredContent["items"][0]["id"]
            dirs = await s.call_tool("list_directories", {})
            self.assertEqual(dirs.structuredContent["directories"][0]["id"], 0)
            args = dict(
                media_id=mid,
                season=1,
                mode="from",
                start=2,
                resolutions=["1080p"],
                directory_id=0,
            )
            self.assertTrue(
                (
                    await s.call_tool("create_subscription", dict(args, cleanup_days=7))
                ).isError
            )
            created = await s.call_tool("create_subscription", args)
            self.assertFalse(created.isError, str(created))
            self.assertTrue((await s.call_tool("create_subscription", args)).isError)
            sub = dict(subscription_id=created.structuredContent["id"])
            self.assertFalse((await s.call_tool("pause_subscription", sub)).isError)
            self.assertFalse((await s.call_tool("resume_subscription", sub)).isError)
        async with mcp(self.app, b["token"]) as s:
            self.assertEqual(
                (await s.call_tool("list_subscriptions", {})).structuredContent[
                    "subscriptions"
                ],
                [],
            )
            self.assertTrue((await s.call_tool("pause_subscription", sub)).isError)
            self.assertTrue((await s.call_tool("create_subscription", args)).isError)
        async with mcp(self.app, ro["token"]) as s:
            self.assertEqual(
                len(
                    (await s.call_tool("list_subscriptions", {})).structuredContent[
                        "subscriptions"
                    ]
                ),
                1,
            )
            self.assertTrue((await s.call_tool("pause_subscription", sub)).isError)
        panel = (await self.c.get("me/agent")).json()
        self.assertEqual(len(panel["keys"]), 2)
        self.assertNotIn(a["token"], json.dumps(panel))
        self.assertNotIn("events", panel)
        events = (await self.c.get("me/agent/events")).json()
        self.assertIn("SCOPE", {e["outcome"] for e in events})
        self.assertNotIn("远岸", json.dumps(panel, ensure_ascii=False))

    async def test_revocation(self):
        async with self.sandbox():
            await self.revocation()

    async def revocation(self):
        a = await self.issue(self.reader, True)
        url = "http://127.0.0.1/mcp"
        headers = {"Authorization": "Bearer " + a["token"]}
        self.assertEqual((await self.c.post(url, headers=headers)).status_code, 403)
        path = "me/agent/" + a["id"]
        self.assertEqual((await self.c.delete(path)).status_code, 404)
        self.assertEqual((await self.reader.delete(path)).status_code, 200)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app)) as c:
            self.assertEqual((await c.post(url, headers=headers)).status_code, 401)
            self.assertEqual((await c.post(url)).status_code, 401)

    async def test_identity_and_site_changes(self):
        async with self.sandbox():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app)
            ) as c:
                for statement in [
                    "UPDATE agent_keys SET expires=0",
                    "UPDATE users SET epoch=epoch+1 WHERE username='reader'",
                    "UPDATE sites SET members=0 WHERE id='demo'",
                ]:
                    a = await self.issue(
                        self.c if "expires" in statement else self.reader
                    )
                    with self.app.state.store.transaction(True) as db:
                        db.execute(statement)
                    r = await c.post(
                        base.BASE + "/mcp",
                        headers={"Authorization": "Bearer " + a["token"]},
                    )
                    self.assertEqual(r.status_code, 401)
                    if "epoch" in statement:
                        await self.reader.post(
                            "sessions", json={"username": "reader", "password": self.pw}
                        )

    async def test_site_and_cleanup(self):
        async with self.sandbox():
            keys = [
                await self.issue(self.reader, True, site) for site in ("demo", "backup")
            ]
            async with mcp(self.app, keys[0]["token"]) as s:
                hit = (
                    await s.call_tool("search_series", {"query": "夜航"})
                ).structuredContent["items"][0]
                args = dict(
                    media_id=hit["id"],
                    season=1,
                    mode="future",
                    start=None,
                    resolutions=["1080p"],
                    directory_id=0,
                    cleanup_days=7,
                    confirm_cleanup=True,
                )
                r = await s.call_tool("create_subscription", args)
                self.assertFalse(r.isError, str(r))
                self.assertEqual(r.structuredContent["start"], 13)
                self.assertEqual(r.structuredContent["cleanup"]["days"], 7)
            async with mcp(self.app, keys[1]["token"]) as s:
                self.assertEqual(
                    (await s.call_tool("list_subscriptions", {})).structuredContent[
                        "subscriptions"
                    ],
                    [],
                )
                self.assertTrue(
                    (
                        await s.call_tool(
                            "pause_subscription",
                            dict(subscription_id=r.structuredContent["id"]),
                        )
                    ).isError
                )
                self.assertTrue(
                    (await s.call_tool("create_subscription", args)).isError
                )

    async def test_bound_source_and_isolated_downloader(self):
        import test_sources

        from cola2 import subscriptions

        await base.Foundation.asyncSetUp(self)
        fx = test_sources.Migration()
        fx.addCleanup = self.addCleanup
        fx.pw = self.pw
        fx.root = self.root
        fx.connectors()
        async with base.service(self.root, hub=fx.hub) as c:
            await fx.setup_sites(c)
            key = await self.issue(c, True, "blue")
            app = c._transport.app
            async with mcp(app, key["token"]) as s:
                hit = await s.call_tool("search_series", {"query": "Harbor"})
                self.assertFalse(hit.isError, str(hit))
                item = hit.structuredContent["items"][0]
                self.assertEqual(fx.hosts, ["blue"])
                args = dict(
                    media_id=item["id"],
                    season=1,
                    mode="latest",
                    start=None,
                    resolutions=["1080p"],
                    directory_id=0,
                )
                created = await s.call_tool("create_subscription", args)
                self.assertFalse(created.isError, str(created))
                self.assertEqual(created.structuredContent["start"], 8)
                self.assertEqual(fx.adds, 0)
            with app.state.store.transaction(True) as db:
                db.execute("update subscriptions set due=0")
            for _ in range(2):
                subscriptions.tick(app.state.store, fx.hub, app.state.sink)
            self.assertEqual(fx.adds, 1)
            self.assertNotIn("green", fx.hosts)
