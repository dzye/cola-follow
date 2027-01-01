import unittest
from unittest.mock import patch

import test_foundation as base

from cola2 import attendance, tasks
from cola2.db import Database


def snapshot(day, history=False):
    keys = list(attendance.LABELS)[:8]  # The historical calendar fixture predates additional sites.

    def build(s, i, d, code):
        target = attendance.stamp(d, "09:00")
        return dict(
            site=s,
            day=d,
            at="09:00" if code else "18:00",
            revision=1,
            started=target if code else None,
            finished=target + 4 if code else None,
            result=code,
            amount=5 if code == "confirmed" else None,
            daily=1 if s == "colapt" else None,
        )

    receipts = [
        build(s, i, day.isoformat(), code)
        for i, (s, code) in enumerate(
            zip(keys, ["claimed"] + ["confirmed"] * 4 + ["login", "uncertain", None])
        )
    ]
    days = {day.isoformat(): 1}
    if history:
        for n in range(1, day.day):
            d = day.replace(day=n).isoformat()
            days[d] = 1
            receipts.extend(
                build(s, i, d, "login" if i == 1 and n in (3, 16, 25) else "confirmed")
                for i, s in enumerate(keys)
            )
    return dict(
        instance="a" * 32,
        revision=1,
        plan={
            **{s: dict(enabled=False, time="09:00") for s in attendance.LABELS},
            **{r["site"]: dict(enabled=True, time=r["at"]) for r in receipts[:8]},
        },
        synced={},
        checks={},
        events=receipts,
        days=days,
        changes=[],
    )


class Center(unittest.IsolatedAsyncioTestCase):
    admin = base.Foundation.admin
    member = base.Foundation.member
    select = base.Foundation.select

    async def asyncSetUp(self):
        await base.Foundation.asyncSetUp(self)
        self.c = await self.enterAsyncContext(base.service(self.root))
        await self.admin(self.c)
        self.receiver = self.c._transport.app.state.receiver

    async def test_isolation(self):
        await self.c.post(
            "me/deliveries",
            json=await self.select(self.c),
            headers={"Idempotency-Key": "example-1"},
        )
        board = (await self.c.get("me/tasks?view=overview")).json()
        self.assertEqual(board["trend"][-1]["total"], 1)
        own = (await self.c.get("me/tasks")).json()
        item = own["items"][0]
        self.assertNotIn("items", item)
        self.assertNotIn("calendar", own)
        url = "me/tasks/detail?runKind=delivery&runId=" + item["id"]
        self.assertTrue((await self.c.get(url)).json()["items"])
        self.assertNotIn("batch", str(own))
        self.assertNotIn(
            own["items"][0]["title"], (await self.c.get("system/tasks")).text
        )
        await self.member(self.c)
        self.assertFalse((await self.c.get("me/tasks")).json()["items"])
        self.assertEqual((await self.c.get(url)).status_code, 404)
        self.assertEqual(
            (await self.c.get("system/tasks?view=calendar")).status_code, 403
        )
        self.assertEqual((await self.c.post("system/attendance/sync")).status_code, 403)
        self.assertEqual(
            (
                await self.c.patch(
                    "system/attendance/ptsbao", json=dict(enabled=True, time="09:30")
                )
            ).status_code,
            403,
        )

        self.assertEqual(
            (
                await self.c.get("me/records/" + own["items"][0]["id"] + "/timeline")
            ).status_code,
            404,
        )

    async def test_receiver_unconfigured(self):
        board = (await self.c.get("system/tasks?view=overview")).json()
        self.assertFalse(board["receiver"]["configured"])
        self.assertFalse(board["trend"][-1]["known"])
        self.assertEqual((await self.c.post("system/attendance/sync")).status_code, 409)
        self.assertEqual(
            (
                await self.c.patch(
                    "system/attendance/colapt", json=dict(time="25:42", enabled=False)
                )
            ).status_code,
            422,
        )

    async def test_noop_checks_and_filters(self):
        store = Database(self.root)
        uid = (await self.c.get("me")).json()["id"]
        t = attendance.stamp("2026-12-30", "08:01")
        with store.transaction(True) as db:
            db.execute(
                "INSERT INTO subscriptions(id,owner,work,season,start,created,title) VALUES('demo',?,'demo',1,1,?,'sample')",
                (uid, t),
            )
            for n in range(3):
                db.execute(
                    """INSERT INTO checks(id,owner,subscription,created,summary,started,trigger_kind,outcome) VALUES(?,?,'demo',?, ?,?,'scheduled','success')""",
                    (
                        str(n),
                        uid,
                        t + n * 600,
                        "新增 0 集，关联 0 集，异常 0 项",
                        t + n * 600,
                    ),
                )
        with patch.object(tasks, "now", return_value=t + 1600):
            result = (await self.c.get("me/tasks?view=history")).json()
            self.assertEqual(
                (await self.c.get("me/tasks?view=overview")).json()["trend"][-1][
                    "total"
                ],
                3,
            )
            self.assertEqual(result["items"][0]["count"], 3)
            self.assertEqual(
                (
                    await self.c.get(
                        "me/tasks/detail?runKind=follow&runId="
                        + result["items"][0]["id"]
                    )
                ).json()["first"],
                t,
            )
            self.assertEqual(
                (await self.c.get("me/tasks?trigger=manual")).json()["total"], 0
            )

    async def test_month_sample_and_gap(self):
        t = attendance.stamp("2026-12-30", "10:30")
        x = snapshot(attendance.day_at(t), True)
        with (
            patch.object(self.receiver, "path", "test"),
            patch.object(self.receiver, "exchange", return_value=x),
            patch.object(attendance, "now", return_value=t),
            patch.object(tasks, "now", return_value=t),
        ):
            self.assertEqual(
                (await self.c.post("system/attendance/sync")).status_code, 200
            )
            result = (await self.c.get("system/tasks?view=calendar")).json()
            today = (await self.c.get("system/tasks?view=overview")).json()["trend"][-1]
            self.assertEqual(
                [
                    today[s]
                    for s in (
                        "done",
                        "expected",
                        "failed",
                        "unknown",
                        "pending",
                        "total",
                    )
                ],
                [5, 8, 1, 1, 1, 7],
            )
            self.assertEqual(
                [
                    result["report"][s]
                    for s in ("done", "expected", "rate", "full", "streak")
                ],
                [229, 232, 98.7, 26, 4],
            )
            self.assertEqual(
                (await self.c.get("system/tasks?view=calendar&site=ptsbao")).json()[
                    "report"
                ]["streak"],
                4,
            )
            future = (
                await self.c.get("system/tasks?view=calendar&day=2026-12-31")
            ).json()
            self.assertTrue(all(e["status"] == "forecast" for e in future["details"]))
            x["days"].pop("2026-12-16")
            await self.c.post("system/attendance/sync")
            self.assertIsNone(
                (await self.c.get("system/tasks?view=calendar")).json()["report"][
                    "rate"
                ]
            )
            self.assertEqual(
                (
                    await self.c.patch(
                        "system/attendance/colapt",
                        json=dict(enabled=False, time="09:00"),
                        headers={"If-Match": "9"},
                    )
                ).status_code,
                412,
            )
            with patch.object(self.receiver, "exchange", side_effect=OSError("secret")):
                resp = await self.c.post("system/attendance/sync")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("secret", resp.text)
                last = (await self.c.get("system/tasks?view=overview")).json()
                self.assertFalse(last["receiver"]["online"])
                self.assertEqual(last["trend"][-1]["done"], 5)

    async def test_bad_response_redacted(self):
        with (
            patch.object(self.receiver, "path", "test"),
            patch.object(
                self.receiver, "exchange", return_value={"session": "sensitive"}
            ),
        ):
            r = await self.c.post("system/attendance/sync")
            self.assertEqual(r.status_code, 503)
            self.assertNotIn("sensitive", r.text)
            self.assertNotIn("sensitive", (await self.c.get("system/tasks")).text)

    async def test_retention(self):
        with Database(self.root).transaction(True) as db:
            db.execute(
                "INSERT INTO operations(id,client,hash,file_index,state) VALUES('1','q','abc',0,'accepted')"
            )
            db.execute(
                "INSERT INTO transfer_log VALUES('1',1,'unknown',NULL),('1',1,'paused',0.25)"
            )
        params = dict(json=dict(detail=7, daily=90), headers={"If-Match": "1"})
        snap = (await self.c.post("system/history/preview", **params)).json()
        self.assertEqual(snap["count"], 1)
        self.assertEqual(
            (await self.c.patch("system/history", **params)).status_code, 200
        )
        self.assertEqual(
            (await self.c.patch("system/history", **params)).status_code, 412
        )
