import json
import os
import unittest
from unittest.mock import patch

import test_foundation as base

from cola2 import seed_issues as si


class SeedIssues(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin
    member = base.Foundation.member

    def setUp(self):
        self.task = t = dict(
            hash="b" * 40,
            added_on=1,
            save_path="/secret-path",
            progress=1,
            seeding_time=800000,
            state="stalledUP",
            files=[dict(index=2, name="secret-name", priority=1, progress=1, size=30)],
            trackers=["2"],
        )
        t["evidence"] = dict(signature=si.signature(t), files=[[2, "missing", None]])
        self.snap = dict(instance="lab", tasks=[t], observed=si.now())
        self.a = dict(
            site="demo",
            release=12,
            observed=si.now(),
            match="hash",
            rule="minimum",
            minimum=86400,
            seconds=86400,
            hr=False,
            completed=True,
        )
        self.row = dict(instance="lab", hash=t["hash"], added_on=1, account=self.a)

    def item(self):
        return si.report(self.snap, [self.row])["items"][0]

    def test_hours(self):
        self.assertEqual(self.item()["action"], "review")
        self.a["seconds"] = 3600
        self.assertEqual(self.item()["remaining"], 82800)
        self.assertEqual(self.item()["action"], "blocked")
        self.a.update(
            rule="remaining",
            minimum=None,
            remaining=295200,
            seconds=None,
            match="manual",
        )
        self.assertEqual(self.item()["remaining"], 295200)
        self.assertFalse(self.item()["can_delete"])

    def test_no_inference(self):
        for k, v in (("added_on", 2), ("instance", "other"), ("hash", "c" * 40)):
            with patch.dict(self.row, {k: v}):
                self.assertIsNone(self.item()["account"])
        for change in [
            dict(hr=True),
            dict(match="manual"),
            dict(observed=si.now() - 86402),
            dict(completed=False),
        ]:
            with patch.dict(self.a, change):
                self.assertNotEqual(self.item()["action"], "review")
        self.task["files"][0]["size"] = 40
        self.assertIsNone(self.item()["missing"])
        self.assertNotEqual(self.item()["action"], "review")

    def test_tracker(self):
        self.task["evidence"]["files"][0][1] = "ok"
        self.assertFalse(si.report(self.snap, [self.row])["items"])
        self.task["trackers"] = si.summarize(
            [
                dict(url="** DHT **", status=2),
                dict(
                    url="https://secret/abc",
                    status=5,
                    msg="Unregistered torrent secret",
                ),
            ]
        )
        self.assertTrue(self.item()["problem"])
        self.assertEqual(self.item()["tracker"], "未注册类错误")
        self.assertNotIn("secret", str(self.item()))

    async def test_admin_only(self):
        path = self.root.resolve() / "snapshot.json"
        url = "admin/seed-issues"
        with patch.dict(os.environ, COLA2_SEED_AUDIT_FILE=str(path)):
            async with base.service(self.root) as c:
                await self.admin(c)
                path.write_text(
                    json.dumps(dict(snapshot=self.snap, accounts=[self.row]))
                )
                path.chmod(0o644)
                self.assertEqual((await c.get(url)).status_code, 409)
                path.chmod(0o600)
                r = await c.get(url)
                item = r.json()["items"][0]
                self.assertNotIn("account", item)
                detail = url + "/" + item["id"]
                self.assertEqual((await c.get(detail)).json(), self.item())
                self.assertNotIn(self.task["hash"], r.text)
                await self.member(c)
                self.assertEqual((await c.get(url)).status_code, 403)
                self.assertEqual((await c.get(detail)).status_code, 403)

    def test_collect_private_snapshot(self):
        from unittest.mock import Mock

        q = Mock(base="http://localhost", user="test")
        task = dict(
            self.task,
            save_path="/downloads/show",
            trackers=[dict(url="https://example.org/private", status=2)],
        )
        q.find_many.return_value = {task["hash"]: task}
        q.files.return_value = task["files"]
        q.seeding_rows.return_value = [task]
        cfg = dict(
            instance="lab", qb_root="/downloads", audit_root=str(self.root.resolve())
        )
        with (
            patch("cola2.legacy_snapshot.QB", return_value=q),
            patch.object(si, "QB", return_value=q),
        ):
            snap = si.collect(cfg)
        self.assertNotIn("example.org", str(snap))
        item = si.report(snap, [self.row])["items"][0]
        self.assertEqual((item["missing"], item["tracker"]), (1, "正常"))
        self.assertEqual(
            [c[0] for c in q.method_calls], ["find_many", "files", "seeding_rows"]
        )
