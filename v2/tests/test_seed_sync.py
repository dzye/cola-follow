import json
import os
import unittest
from unittest.mock import Mock, patch

import test_foundation as base

from cola2 import seed_sources as sources
from cola2 import seed_sync as sync
from cola2.db import Database


class Sync(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin

    def setUp(self):
        self.h = "c" * 40
        self.cfg = dict(
            minutes=60,
            qb=dict(instance="lab", qb_root="/downloads", audit_root="/missing"),
            bindings=[
                dict(site="dc", release=3, hash=self.h, instance="lab", added_on=1)
            ],
            cookies={"dc": "private-session"},
        )
        self.q = Mock()
        self.q.find_many.return_value = {
            self.h: dict(
                hash=self.h,
                added_on=1,
                state="stalledUP",
                progress=1,
                save_path="/downloads/a",
                seeding_time=900000,
            )
        }
        self.q.files.return_value = [
            dict(index=1, name="a", size=1, progress=1, priority=1)
        ]
        self.q.call.return_value = b'[{"url":"https://example.org/passkey","status":2}]'

    def test_nexus(self):
        html = '<tr><th>标题</th><th>做种时间</th></tr><tr><td><a href="details.php?id=34&amp;x=5">x</a></td><td>2天03:04:05</td></tr>'
        self.assertEqual(sources.nexus(html, {34})[34]["seconds"], 183845)
        self.assertFalse(sources.nexus(html, {3}))
        with patch.object(
            sources, "fetch", side_effect=["userdetails.php?id=8", html]
        ) as get:
            self.assertIn(34, sources.read_site("nova", "session", {34}))
            self.assertEqual(
                get.call_args.args[-1],
                "/getusertorrentlistajax.php?userid=8&type=completed",
            )

    def test_cola_paging(self):
        with patch.object(
            sources,
            "fetch",
            side_effect=[
                json.dumps(dict(total_pages=2, items=[])),
                json.dumps(
                    dict(
                        total_pages=2,
                        items=[dict(torrent_id=1, seed_seconds=0, state="downloading")],
                    )
                ),
            ],
        ):
            a = sources.read_site("cola", "cookie", {1, 2})
            self.assertEqual(a[1]["rule"], "partial")
            self.assertNotIn(2, a)

    def test_expiry(self):
        with (
            patch.object(sync, "QB", return_value=self.q),
            patch.object(sources, "fetch", side_effect=ValueError("session")),
        ):
            d, status, _ = sync.refresh(self.cfg)
            self.assertEqual(status, "failed")
            self.assertIsNone(d["items"][0]["account"]["seconds"])
            self.cfg["bindings"][0]["added_on"] = 9
            with self.assertRaises(ValueError):
                sync.refresh(self.cfg)

    def test_no_redirect(self):
        with patch.object(sources.http.client, "HTTPSConnection") as conn:
            c = conn.return_value
            c.getresponse.return_value.status = 302
            with self.assertRaises(ValueError):
                sources.read_site("dc", "secret", {3})
            self.assertEqual(c.request.call_count, 1)
            self.assertEqual(c.request.call_args.args[0], "GET")

    async def test_journal(self):
        store = Database(self.root)
        store.start()
        path = self.root.resolve().parent / (self.root.name + ".json")
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(json.dumps(self.cfg))
        path.chmod(0o600)
        with (
            patch.dict(os.environ, {sync.ENV: str(path)}),
            patch.object(sync, "QB", return_value=self.q),
            patch.object(
                sources,
                "fetch",
                side_effect=[
                    '{"user":{"id":1}}',
                    '[{"torrent":{"id":3},"seedtime":31,"seedtime_left":29,"hnr":"no"}]',
                ],
            ) as get,
        ):
            sync.tick(store)
            sync.tick(store)
            self.assertEqual(get.call_count, 2)
            store.close()
            async with base.service(self.root) as c:
                await self.admin(c)
                d = await c.get("admin/seed-issues")
                self.assertEqual(d.json()["items"][0]["remaining"], 29)
                self.assertNotIn("private-session", d.text)
                r = (await c.get("system/tasks?kind=seed_sync&view=history")).json()
                self.assertEqual(r["items"][0]["status"], "success")
                self.assertTrue(
                    any(
                        p["kind"] == "seed_sync" and p["interval"] == 60
                        for p in (await c.get("system/tasks?view=plans")).json()[
                            "plans"
                        ]
                    )
                )
                self.assertFalse(
                    (await c.get("me/tasks?kind=seed_sync")).json()["items"]
                )

    def test_due_and_restart(self):
        store = Database(self.root)
        store.start()
        self.addCleanup(store.close)
        path = self.root.resolve().parent / (self.root.name + ".json")
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(json.dumps(self.cfg))
        path.chmod(0o600)
        with (
            patch.dict(os.environ, {sync.ENV: str(path)}),
            patch.object(
                sync,
                "refresh",
                return_value=({"items": [], "observed": 100}, "success", "ok"),
            ) as run,
            patch.object(sync, "now", return_value=100) as clock,
        ):
            sync.tick(store)
            store.close()
            store.start()
            clock.return_value = 3699
            sync.tick(store)
            self.assertEqual(run.call_count, 1)
            clock.return_value = 3700
            sync.tick(store)
            self.assertEqual(run.call_count, 2)
            path.chmod(0o644)
            clock.return_value = 7300
            sync.tick(store)
            self.assertEqual(run.call_count, 2)
            with store.transaction() as db:
                self.assertIsNone(
                    db.execute("select report from seed_sync").fetchone()[0]
                )
                self.assertEqual(
                    db.execute(
                        "select count(*) from maintenance_runs where kind='seed_sync' and status='failed'"
                    ).fetchone()[0],
                    1,
                )

    def test_paired_never_falls_back(self):
        with (
            patch.object(sync, "QB", return_value=self.q),
            patch.object(sources, "read_site") as legacy,
        ):
            shared = Mock(side_effect=ValueError("unavailable"))
            result, status, _ = sync.refresh(self.cfg, shared)
            shared.assert_called_once_with("dc", {3})
            self.assertEqual(status, "failed")
            self.assertIsNone(result["items"][0]["account"]["seconds"])
            legacy.assert_not_called()
