"""The dashboard reads real SQLite pages without accessing a downloader or real media."""
import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from app.clients import Problem
from app.server import Application
from app.state import Store


class DashboardPagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("app.cleanup.guard.ready", return_value=(True, "")))
        self.restart()

    def restart(self):
        self.store = Store(self.temp)
        self.app = Application(self.store, "test", site_factory=None, qb_factory=None)

    def page(self, **options):
        return self.app.action("/api/dashboard", options)

    def subscribe(self, title):
        sid = self.store.add_sub({"media_id": title, "title": title}, 1, 1, [], "/downloads/" + title)
        return self.store.current(sid)

    def reserve(self, sub, n, name="Release", numbers=None):
        job = self.store.reserve(sub, {"id": n, "release_name": name}, numbers or {n},
                                 f"{n:040x}", str(n) if not numbers else f"{min(numbers)}–{max(numbers)}")
        self.assertIsNotNone(job)
        return job["id"]

    def test_independent_pages_survive_restart_and_preserve_unpaged_calls(self):
        owner = self.subscribe("旧剧")
        for n in range(1, 64):
            self.reserve(owner, n)
        self.store.write("UPDATE jobs SET updated=100, state='sent'")
        for i in range(12):
            self.subscribe(f"新剧{i}")
        self.restart()
        original = self.app.dashboard()
        self.assertEqual(len(original["subscriptions"]), 13)
        self.assertEqual(len(original["history"]), 50)
        result = self.page(page_size=20, subscriptions={"page": 2, "page_size": 10}, history={"page": 4})
        self.assertEqual([s["id"] for s in result["subscriptions"]], [3, 2, 1])
        self.assertEqual([j["id"] for j in result["history"]], [3, 2, 1])
        self.assertEqual(result["pagination"]["history"], {"page": 4, "pages": 4, "total": 63, "page_size": 20})
        self.assertEqual(result["pagination"]["subscriptions"], {"page": 2, "pages": 2, "total": 13, "page_size": 10})
        self.assertEqual(result["subscriptions"][-1]["queued"], 63)
        self.assertEqual(self.page(history={"page": 99999})["pagination"]["history"]["page"], 7)
        for job in result["history"]:
            self.assertIn("created", job)
            self.assertNotIn("hash", job)
            self.assertNotIn("replacement_json", job)
            self.assertEqual(job["cleanup"]["subscription_id"], owner["id"])

    def test_literal_search_in_both_lists_and_episode_membership(self):
        owner = self.subscribe("海岸_100%")
        self.subscribe("海岸A1000")
        self.reserve(owner, 2, "Pack_标记%", {2, 3, 4})
        self.reserve(owner, 5, "Pack-标记X")
        self.store.write("UPDATE jobs SET actual_path='/archive/Series' WHERE id=1")
        for term in (" Pack_ ", "标记%", "2–4", "3", "第 3 集", "s01e03", "/archive/series"):
            with self.subTest(term=term):
                result = self.page(subscriptions={"query": "/DOWNLOADS/海岸_100%"}, history={"query": term})
                self.assertEqual([s["id"] for s in result["subscriptions"]], [owner["id"]])
                self.assertEqual([j["id"] for j in result["history"]], [1])
                self.assertEqual(result["subscription_count"], 2)
        result = self.page(subscriptions={"query": "' OR 1=1 --", "page": 5}, history={"query": "S02E03"})
        for key in ("subscriptions", "history"):
            self.assertFalse(result[key])
            self.assertEqual(result["pagination"][key], {"page": 1, "pages": 1, "total": 0, "page_size": 10})

    def test_sql_page_bounds_file_details_and_keeps_season_summary_on_demand(self):
        owner = self.subscribe("长剧")
        for n in range(1, 64):
            self.reserve(owner, n)
        self.store.write("UPDATE jobs SET updated=100, state='sent'")
        self.store.write("UPDATE cleanup_files SET snapshot=?", (json.dumps({"completed_at": 100, "size": 50}),))
        self.store.write("UPDATE cleanup_rules SET keep=2")
        statements = []
        original = self.store.db

        @contextmanager
        def trace():
            with original() as db:
                db.set_trace_callback(statements.append)
                yield db

        cleanup = self.app.cleanup
        with patch.object(self.store, "db", trace), patch.object(cleanup, "_status", wraps=cleanup._status) as status:
            result = self.page(history={"page": 6})
            self.assertEqual(status.call_count, 10)
        sql = [" ".join(stmt.split()) for stmt in statements]
        self.assertTrue(any("ORDER BY j.updated DESC,j.id DESC LIMIT 10 OFFSET 50" in stmt for stmt in sql))
        self.assertTrue(any("ORDER BY s.id DESC LIMIT 10 OFFSET 0" in stmt for stmt in sql))
        self.assertEqual([j["id"] for j in result["history"]], list(range(13, 3, -1)))
        self.assertTrue(all(j["cleanup"]["state"] == "scheduled" for j in result["history"]))
        summary = cleanup.action({"action": "summary", "id": owner["id"]})
        self.assertNotIn("items", summary)
        self.assertEqual(summary["cleanup"]["planned_bytes"], 61 * 50)
        self.assertEqual(summary["cleanup"], self.app.dashboard()["subscriptions"][0]["cleanup"])

    def test_paged_protection_matches_action_versions_with_ineligible_newer_jobs(self):
        sub = self.subscribe("混合任务")
        for n in range(1, 6):
            self.reserve(sub, n)
        self.reserve(sub, 6, numbers={6, 7})
        self.store.write("UPDATE cleanup_rules SET keep=1")
        self.store.write("UPDATE jobs SET state='sent' WHERE id!=5")
        self.store.write("UPDATE jobs SET replacement_json='{}' WHERE id=4")
        self.store.write("UPDATE cleanup_files SET snapshot=? WHERE job_id!=3",
                         (json.dumps({"completed_at": 100, "size": 50}),))
        actual = {job["id"]: job["cleanup"] for job in self.page()["history"]}
        plan = self.app.cleanup.action({"action": "list", "id": sub["id"]})
        self.assertEqual(actual, {item["id"]: item["cleanup"] for item in plan["items"]})
        self.assertEqual(actual[2]["state"], "protected")

    def test_off_page_subscription_preserves_whole_season_protection_and_move_guards(self):
        owner = self.subscribe("不在订阅页")
        sid = owner["id"]
        self.reserve(owner, 1, "Older")
        self.reserve(owner, 2, "Newer")
        self.store.write("UPDATE jobs SET state='sent'")
        self.store.write("UPDATE cleanup_files SET snapshot=?", (json.dumps({"completed_at": 100, "size": 50}),))
        self.store.write("UPDATE cleanup_rules SET keep=1")
        self.subscribe("已暂停")
        self.store.write("UPDATE subscriptions SET active=0 WHERE id!=?", (sid,))
        options = {"subscriptions": {"query": "已暂停"}, "history": {"query": "older"}}
        result = self.page(**options)
        self.assertTrue(result["can_check"])
        job, = result["history"]
        self.assertEqual(job["subscription"], {"id": sid, "title": owner["title"], "season": 1, "moving": False})
        self.assertEqual(job["cleanup"]["state"], "scheduled")
        self.assertTrue(job["cleanup"]["can_delete"])
        latest = self.page(history={"query": "newer"})["history"][0]
        self.assertEqual(latest["cleanup"]["state"], "protected")
        self.assertFalse(latest["cleanup"]["can_delete"])
        self.store.write("INSERT INTO subscription_moves VALUES(?, '/new', '{}', 'moving', 2, 0, '')", (sid,))
        for state in ("moving", "failed"):
            self.store.write("UPDATE subscription_moves SET state=?", (state,))
            result = self.page(**options)
            self.assertFalse(result["can_check"])
            self.assertEqual(result["moving_id"], sid if state == "moving" else None)
            job, = result["history"]
            self.assertTrue(job["subscription"]["moving"])
            self.assertFalse(job["cleanup"]["can_delete"])
            with self.assertRaises(Problem) as error:
                self.app.action("/api/cleanup", {"id": sid, "job_id": job["id"], "action": "pin",
                                                "version": job["cleanup"]["version"]})
            self.assertEqual(error.exception.status, 409)

    def test_failed_move_preserves_retention_across_search_and_restart(self):
        sid = self.subscribe("迁移这部剧")["id"]
        self.subscribe("其他订阅")
        self.store.write("INSERT INTO subscription_moves VALUES(?, '/new', '{}', 'moving', 2, 0, '')", (sid,))
        for plan, mode in (({}, "restart"), ({"retention": "keep"}, "keep"), ({"retention": "disable"}, "disable")):
            self.store.write("UPDATE subscription_moves SET plan=?", (json.dumps(plan),))
            self.restart()
            item, = self.page(subscriptions={"query": "迁移这部剧"})["subscriptions"]
            self.assertEqual(item["move"]["state"], "failed")
            self.assertEqual(item["move"]["retention"], mode)
            self.assertEqual(item["move"], self.app.dashboard()["subscriptions"][-1]["move"])

    def test_recreated_season_does_not_claim_removed_history(self):
        self.store.save_config({"api_key": "offline"})
        old = self.subscribe("重订")
        for n in range(1, 53):
            self.reserve(old, n)
        self.store.write("UPDATE jobs SET state='cleaned' WHERE id=1")
        self.store.write("UPDATE cleanup_files SET requested=100,deleted=101 WHERE job_id=1")
        self.app.action("/api/subscription", {"action": "remove", "id": old["id"]})
        new = self.subscribe("重订")
        self.restart()
        result = self.page(history={"page": 6})
        self.assertEqual(result["subscriptions"][0]["id"], new["id"])
        pending, cleaned = result["history"]
        self.assertIsNone(pending["subscription"])
        self.assertIsNone(pending["cleanup"])
        self.assertIsNone(cleaned["subscription"])
        self.assertEqual(cleaned["cleanup"]["state"], "deleted")
        self.assertFalse(cleaned["cleanup"]["can_manage"])

    def test_invalid_values_rejected(self):
        for query in ({"page_size": 5}, {"history": None}, {"subscriptions": 1}, {"history": {"page": 0}},
                      {"subscriptions": {"page": True}}, {"subscriptions": {"page_size": 10.0}},
                      {"history": {"query": "x" * 161}}, {"history": {"query": "\x00"}}):
            with self.subTest(query=query), self.assertRaises(Problem):
                self.page(**query)
