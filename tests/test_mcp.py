import json
import tempfile
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.mcp_server import make_mcp_app
from app.server import Application
from app.state import Store


MEDIA = {"media_id": "demo-123", "title": "测试剧/第一季", "original_title": "Example",
         "year": 2026, "category": "tv", "episode_count": 12,
         "series": {"season_number": 1}, "douban_id": "123"}


class FakeSite:
    def page(self, params, page, size=50):
        return {"items": [{"media": MEDIA, "versions": []}], "total_pages": 1}


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.store.save_config({"api_key": "SITE_SECRET", "qb_pass": "QB_SECRET",
                                "qb_url": "http://qb", "save_path": "/downloads/电视剧", "interval": 15})
        self.store.add_directory("番剧", "/downloads/番剧")
        self.application = Application(self.store, "admin", site_factory=lambda _: FakeSite())
        self.token = self.application.agent_token_action({"action": "create", "name": "Hermes"})["token"]
        self.asgi = make_mcp_app(self.application)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.asgi),
                                      headers={"Authorization": "Bearer " + self.token}, trust_env=False)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.tmp.cleanup()

    async def test_authentication_and_browser_origin(self):
        transport = httpx.ASGITransport(app=self.asgi)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as anonymous:
            self.assertEqual((await anonymous.post("http://cola/mcp")).status_code, 401)
            self.assertEqual((await anonymous.post("http://cola/mcp", headers={"Authorization": "Bearer wrong"})).status_code, 401)
        self.assertEqual((await self.http.post("http://cola/mcp", headers={"Origin": "https://untrusted.example"})).status_code, 403)
        rows = self.store.rows("SELECT * FROM agent_tokens")
        self.assertNotIn(self.token, json.dumps(rows))
        self.assertTrue(self.store.revoke_agent_token(rows[0]["id"]))
        self.assertEqual((await self.http.post("http://cola/mcp")).status_code, 401)

    async def test_real_protocol_subscription_flow_and_audit(self):
        async with self.asgi.inner.router.lifespan_context(self.asgi.inner):
            async with streamable_http_client("http://cola/mcp", http_client=self.http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    self.assertEqual(set(tools), {"search_series", "list_directories", "list_subscriptions",
                                                 "create_subscription", "pause_subscription", "resume_subscription"})
                    self.assertTrue(tools["search_series"].annotations.readOnlyHint)
                    self.assertFalse(tools["create_subscription"].annotations.readOnlyHint)
                    search = await session.call_tool("search_series", {"query": "测试剧"})
                    self.assertFalse(search.isError)
                    self.assertEqual(search.structuredContent["items"][0]["id"], MEDIA["media_id"])
                    self.assertNotIn("SITE_SECRET", str(search))
                    directories = await session.call_tool("list_directories", {})
                    self.assertEqual([d["id"] for d in directories.structuredContent["directories"]], [0, 1])
                    args = {"media_id": MEDIA["media_id"], "season": 1, "mode": "from", "start": 1,
                            "resolutions": ["1080p"], "directory_id": 1}
                    wrong_season = await session.call_tool("create_subscription", {**args, "season": 2})
                    self.assertTrue(wrong_season.isError)
                    created = await session.call_tool("create_subscription", args)
                    self.assertFalse(created.isError, str(created))
                    self.assertEqual(created.structuredContent["cleanup"]["days"], 0)
                    self.assertIn("自动清理已关闭", created.structuredContent["message"])
                    self.assertEqual(created.structuredContent["save_path"], "/downloads/番剧/测试剧_第一季")
                    duplicate = await session.call_tool("create_subscription", args)
                    self.assertTrue(duplicate.isError)
                    listed = await session.call_tool("list_subscriptions", {})
                    self.assertEqual(len(listed.structuredContent["subscriptions"]), 1)
                    sub = listed.structuredContent["subscriptions"][0]
                    self.assertEqual(sub["start_mode"], "from")
                    self.assertEqual(sub["cleanup"]["days"], 0)
                    self.assertEqual(sub["start_ep"], 1)
                    sub_id = sub["id"]
                    self.assertFalse((await session.call_tool("pause_subscription", {"subscription_id": sub_id})).isError)
                    self.assertFalse(self.store.current(sub_id)["active"])
                    self.assertFalse((await session.call_tool("resume_subscription", {"subscription_id": sub_id})).isError)
                    self.assertTrue(self.store.current(sub_id)["active"])
                    self.assertNotIn("QB_SECRET", str(listed))
        history = self.store.agent_audit()
        self.assertEqual(sum(row["operation"] == "create_subscription" for row in history), 3)
        self.assertEqual(sum(row["operation"] == "create_subscription" and row["success"] for row in history), 1)
        self.assertTrue(all(row["name"] == "Hermes" for row in history))

    async def test_cleanup_needs_explicit_confirmation_and_pause_reports_policy(self):
        self.store.cache_agent_media([MEDIA])
        args = {"media_id": MEDIA["media_id"], "season": 1, "mode": "from", "start": 1,
                "resolutions": [], "directory_id": 0, "cleanup_days": 7}
        async with self.asgi.inner.router.lifespan_context(self.asgi.inner):
            async with streamable_http_client("http://cola/mcp", http_client=self.http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for changes in ({}, {"confirm_cleanup": False}, {"confirm_cleanup": True, "cleanup_days": -1},
                                    {"confirm_cleanup": True, "cleanup_days": 3651}):
                        result = await session.call_tool("create_subscription", {**args, **changes})
                        self.assertTrue(result.isError, changes)
                    self.assertFalse(self.store.dashboard()["subscriptions"])
                    created = await session.call_tool("create_subscription", {**args, "confirm_cleanup": True})
                    self.assertFalse(created.isError, str(created))
                    self.assertEqual(created.structuredContent["cleanup"]["days"], 7)
                    paused = await session.call_tool("pause_subscription", {"subscription_id": created.structuredContent["id"]})
                    self.assertIn("自动清理仍会", paused.structuredContent["message"])
                    listed = await session.call_tool("list_subscriptions", {})
                    self.assertEqual(listed.structuredContent["subscriptions"][0]["cleanup"]["days"], 7)

    async def test_latest_mode_and_start_validation(self):
        self.store.cache_agent_media([MEDIA])
        args = {"media_id": MEDIA["media_id"], "season": 1, "resolutions": [], "directory_id": 0}
        async with self.asgi.inner.router.lifespan_context(self.asgi.inner):
            async with streamable_http_client("http://cola/mcp", http_client=self.http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for mode, start in (("future", 1), ("latest", 1), ("from", None), ("from", 0), ("from", 10000)):
                        invalid = await session.call_tool("create_subscription", {**args, "mode": mode, "start": start})
                        self.assertTrue(invalid.isError, (mode, start))
                    self.assertEqual(self.store.dashboard()["subscriptions"], [])
                    created = await session.call_tool("create_subscription", {**args, "mode": "latest", "start": None})
                    self.assertFalse(created.isError, str(created))
                    self.assertEqual(created.structuredContent["mode"], "latest")
                    listed = await session.call_tool("list_subscriptions", {})
                    sub = listed.structuredContent["subscriptions"][0]
                    self.assertEqual(sub["start_mode"], "latest")
                    self.assertIsNone(sub["start_ep"])

    async def test_cache_survives_application_restart(self):
        from app.agent import AgentOperations
        AgentOperations(self.application).search("测试剧", 1)
        restarted = Application(Store(self.tmp.name), "admin", site_factory=lambda _: FakeSite())
        result = AgentOperations(restarted).create(MEDIA["media_id"], 1, "future", None, [], 0)
        self.assertEqual(result["save_path"], "/downloads/电视剧/测试剧_第一季")
        sub = self.store.current(result["id"])
        self.assertEqual(sub["start_mode"], "future")
        self.assertIsNone(sub["start_ep"])


if __name__ == "__main__":
    unittest.main()
