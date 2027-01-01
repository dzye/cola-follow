import asyncio
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

import httpx

from cola2.api import build
from cola2.db import Database, Unavailable
from cola2.delivery import Sandbox

BASE = "http://127.0.0.1"
HEADERS = {"Origin": BASE, "X-Cola-Request": "v2"}


@asynccontextmanager
async def service(path, sink=None, hub=None):
    from cola2.connectors import Hub

    app = build(path, sink, hub=hub or Hub())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE + "/api/v2/",
            headers=HEADERS,
        ) as client:
            yield client


class Foundation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pw = secrets.token_urlsafe(20)

    async def admin(self, c):
        data = {"username": "Owner", "password": self.pw}
        r = await c.post(
            "bootstrap/claim",
            json={**data, "code": (self.root / "setup-code").read_text().strip()},
        )
        self.assertEqual(r.status_code, 201, r.text)
        r = await c.post("sessions", json=data)
        self.assertEqual(r.status_code, 200)
        return r.json()

    async def member(self, c):
        r = await c.post("admin/users", json={"username": "reader"})
        self.assertEqual(r.status_code, 201, r.text)
        code = r.json()["code"]
        data = {"code": code, "password": self.pw}
        redeemed = await c.post("activations/redeem", json=data)
        self.assertEqual(redeemed.status_code, 200)
        c.cookies.clear()  # Simulate a second device, preserving the admin session.
        self.assertEqual(
            (await c.post("activations/redeem", json=data)).status_code, 410
        )
        r = await c.post("sessions", json={"username": "READER", "password": self.pw})
        self.assertEqual(r.status_code, 200)
        return r.json()

    async def select(self, c):
        r = await c.post("resource-verifications", json={"work": "coast"})
        return {"verificationId": r.json()["verificationId"], "episode": 8}

    async def test_volume_lock_and_unknown_file(self):
        async with service(self.root) as c:
            await self.admin(c)
            async with service(self.root) as d:
                self.assertEqual(
                    (await d.get(BASE + "/healthz")).json()["reason"], "WRITER_BUSY"
                )
                self.assertEqual((await d.post("sessions", json={})).status_code, 503)
            self.assertEqual((await c.get("me")).status_code, 200)
        async with service(self.root) as c:
            self.assertFalse((await c.get("bootstrap/status")).json()["needsSetup"])
        old = self.root / "cola.sqlite3"
        old.write_bytes(b"untouched")
        async with service(self.root) as c:
            self.assertEqual(
                (await c.get(BASE + "/healthz")).json()["reason"], "INVALID_VOLUME"
            )
        self.assertEqual(old.read_bytes(), b"untouched")

    async def test_setup_race_origin_and_extra_fields(self):
        async with service(self.root) as c:
            data = {
                "username": "owner",
                "password": self.pw,
                "code": (self.root / "setup-code").read_text().strip(),
            }
            self.assertEqual(
                (
                    await c.post(
                        "bootstrap/claim",
                        json=data,
                        headers={"origin": "http://different"},
                    )
                ).status_code,
                403,
            )
            r = await asyncio.gather(
                *(c.post("bootstrap/claim", json=data) for _ in range(2))
            )
            self.assertEqual(sorted(x.status_code for x in r), [201, 409])
            r = await c.post("sessions", json=data)
            self.assertEqual(r.status_code, 422)
            self.assertNotIn(self.pw, r.text)
            self.assertEqual(r.headers["Cache-Control"], "no-store")

    async def test_management(self):
        async with service(self.root) as c:
            a = await self.admin(c)
            hdr = {"If-Match": "1"}
            self.assertEqual(
                (
                    await c.post("admin/users/" + a["id"] + "/disable", headers=hdr)
                ).status_code,
                409,
            )
            user = await self.member(c)
            sid = c.cookies.get("cola2_sid")
            self.assertEqual((await c.get("admin/users")).status_code, 403)
            self.assertEqual((await c.get("system/tasks/summary")).status_code, 403)
            self.assertEqual(
                (await c.post("admin/users", json={"username": "test"})).status_code,
                403,
            )
            await c.post("sessions", json={"username": "owner", "password": self.pw})
            self.assertEqual(
                (await c.post("admin/users", json={"username": "Reader"})).status_code,
                409,
            )
            url = "admin/users/" + user["id"]
            self.assertEqual(
                (await c.post(url + "/disable", headers=hdr)).status_code, 412
            )
            hdr = {"If-Match": str(user["revision"])}
            r = await c.patch(
                url, json={"username": "renamed", "display": "小林"}, headers=hdr
            )
            self.assertEqual(r.json()["id"], user["id"])
            hdr = {"If-Match": str(r.json()["revision"])}
            r = await c.post(url + "/disable", headers=hdr)
            self.assertEqual(r.json()["status"], "disabled")
            self.assertEqual(
                (await c.get("me", headers={"cookie": "cola2_sid=" + sid})).status_code,
                401,
            )
            hdr = {"If-Match": str(r.json()["revision"])}
            r = await c.request(
                "DELETE",
                url,
                json={"username": "renamed", "password": self.pw},
                headers=hdr,
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual((await c.get("admin/users")).json()["total"], 1)
            deleted = (await c.get("admin/users?status=deleted")).json()["items"][0]
            self.assertNotIn("password", deleted)
            r = await c.post(
                url + "/restore", headers={"If-Match": str(deleted["revision"])}
            )
            self.assertEqual(r.json()["status"], "disabled")
            r = await c.get("admin/audit")
            self.assertNotIn(self.pw, r.text)
            self.assertGreaterEqual(r.json()["total"], 6)

    async def test_download_and_subscription_projections(self):
        async with service(self.root) as c:
            await self.admin(c)
            result = await c.post(
                "me/subscriptions",
                json=await self.select(c),
                headers={"Idempotency-Key": "projection-demo"},
            )
            self.assertEqual(result.status_code, 200, result.text)
            page = (await c.get("me/records?pageSize=5")).json()
            self.assertEqual(set(page), {"items", "total", "nextPage"})
            row = page["items"][0]
            self.assertEqual(
                set(row),
                {"id", "title", "season", "episode", "site", "status", "created"},
            )
            url = "me/records/" + row["id"]
            detail = (await c.get(url)).json()
            self.assertIn("protection", detail)
            self.assertIn("stationStatus", detail)
            self.assertIn("history", detail)
            sub = (await c.get("me/subscriptions")).json()["items"][0]
            self.assertNotIn("sources", sub)
            target = "me/subscriptions/" + sub["id"]
            self.assertIn("sources", (await c.get(target)).json())
            await self.member(c)
            for path in [url, target]:
                self.assertEqual((await c.get(path)).status_code, 404)

    async def test_dismissal_is_personal_and_durable(self):
        async with service(self.root) as c:
            await self.admin(c)
            admin = {"cookie": "cola2_sid=" + c.cookies.get("cola2_sid")}
            key = {"Idempotency-Key": "history-001"}
            a = await self.select(c)
            rid = (await c.post("me/subscriptions", json=a, headers=key)).json()["id"]
            await self.member(c)
            b = await self.select(c)
            other = (await c.post("me/subscriptions", json=b, headers=key)).json()["id"]
            url = "me/records/" + rid
            self.assertEqual((await c.delete(url)).status_code, 404)
            self.assertEqual(
                (await c.delete(url, headers=admin)).json(), {"deleted": True}
            )
            self.assertEqual((await c.delete(url, headers=admin)).status_code, 404)
            for path in (url, url + "/timeline", "me/metadata/" + rid):
                self.assertEqual(
                    (await c.get(path, headers=admin)).status_code, 404, path
                )
            for action in ("reconcile", "continue"):
                self.assertEqual(
                    (await c.post(url + "/" + action, headers=admin)).status_code, 404
                )
            self.assertEqual(
                (
                    await c.patch(
                        url + "/protection", json={"pinned": False}, headers=admin
                    )
                ).status_code,
                404,
            )
            for path in (
                "me/records",
                "me/tasks?kind=delivery",
                "me/subtitles?recordId=" + rid,
            ):
                self.assertEqual(
                    (await c.get(path, headers=admin)).json()["total"], 0, path
                )
            self.assertEqual(
                (await c.get("me/tasks/summary", headers=admin)).json(), {}
            )
            self.assertEqual(
                (await c.get("me/cleanup", headers=admin)).json()["items"], []
            )
            self.assertEqual(
                (await c.get("me/subscriptions", headers=admin)).json()["total"], 1
            )
            replay = await c.post("me/subscriptions", json=a, headers={**admin, **key})
            self.assertEqual(replay.status_code, 410)
            self.assertEqual(replay.json()["code"], "HISTORY_REMOVED")
            self.assertEqual(
                (await c.get("me/records")).json()["items"][0]["id"], other
            )
            self.assertEqual((await c.get("me/tasks?kind=delivery")).json()["total"], 1)
        async with service(self.root) as c:
            await c.post("sessions", json={"username": "Owner", "password": self.pw})
            self.assertEqual((await c.get("me/records")).json()["total"], 0)
            self.assertEqual((await c.get("me/subscriptions")).json()["total"], 1)
        self.calls(1)

    async def test_competing_requests(self):
        async with service(self.root) as c:
            await self.admin(c)
            sid = c.cookies.get("cola2_sid")
            a = await self.select(c)
            await self.member(c)
            b = await self.select(c)
            key = {"Idempotency-Key": "request-001"}
            self.assertEqual(
                (await c.post("me/deliveries", json=a, headers=key)).status_code, 410
            )
            self.assertEqual(
                (
                    await c.post(
                        "me/deliveries", json={**b, "owner": "another"}, headers=key
                    )
                ).status_code,
                422,
            )
            admin = {**key, "cookie": "cola2_sid=" + sid}
            r = await asyncio.gather(
                *(
                    c.post(
                        "me/subscriptions" if i % 2 else "me/deliveries",
                        json=b if i % 2 else a,
                        headers=key if i % 2 else admin,
                    )
                    for i in range(8)
                )
            )
            self.assertTrue(all(x.status_code == 200 for x in r), [x.text for x in r])
            self.assertEqual(len({x.json()["id"] for x in r}), 2)
            self.assertEqual(
                (await c.get("me/records/" + r[0].json()["id"])).status_code, 404
            )
            self.assertEqual(
                (
                    await c.get("me/records/" + r[1].json()["id"], headers=admin)
                ).status_code,
                404,
            )
            self.assertEqual(
                (await c.get("me/subscriptions", headers=admin)).json()["total"], 0
            )
            self.assertEqual((await c.get("me/subscriptions")).json()["total"], 1)
            self.assertEqual((await c.get("me/records")).json()["total"], 1)
            self.assertEqual(
                (
                    await c.post(
                        "me/subscriptions", json={**b, "episode": 9}, headers=key
                    )
                ).status_code,
                409,
            )
            self.assertEqual(
                (await c.get("system/tasks/summary", headers=admin)).json(),
                {"accepted": 1},
            )
        self.calls(1)

    def calls(self, count):
        with closing(sqlite3.connect(self.root / "sandbox.sqlite3")) as db:
            self.assertEqual(
                db.execute("select count(*) from calls").fetchone()[0], count
            )

    async def test_lost_receipt(self):
        await self.crash(True)

    async def test_not_sent(self):
        await self.crash(False)

    async def crash(self, accepted):
        class Fault(Sandbox):
            def add(self, op):
                if accepted:
                    super().add(op)
                raise TimeoutError

        async with service(self.root, Fault(self.root / "sandbox.sqlite3")) as c:
            await self.admin(c)
            r = await c.post(
                "me/deliveries",
                json=await self.select(c),
                headers={"Idempotency-Key": "test-lost"},
            )
            self.assertEqual(r.json()["state"], "unknown")
        async with service(self.root) as c:
            await c.post("sessions", json={"username": "Owner", "password": self.pw})
            await self.member(c)
            r = await c.post(
                "me/subscriptions",
                json=await self.select(c),
                headers={"Idempotency-Key": "test-link"},
            )
            self.assertEqual(r.json()["state"], "accepted" if accepted else "unknown")
            self.calls(int(accepted))

    async def test_migration_rollback(self):
        bad = self.root / "bad.sql"
        bad.write_text("CREATE TABLE broken(id INTEGER); INVALID STMT;")
        folder = self.root / "db"
        store = Database(folder)
        with patch("cola2.db.MIGRATIONS", [bad]), self.assertRaises(sqlite3.Error):
            try:
                store.start()
            finally:
                store.close()
        with closing(sqlite3.connect(store.file)) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(
                con.execute(
                    "SELECT name FROM sqlite_master WHERE name='broken'"
                ).fetchone()
            )
        with (
            patch("sqlite3.sqlite_version_info", (3, 50, 4)),
            self.assertRaises(Unavailable),
        ):
            try:
                store.start()
            finally:
                store.close()

    async def test_reset_and_revocation(self):
        async with service(self.root) as c:
            await self.admin(c)
            admin = c.cookies.get("cola2_sid")
            user = await self.member(c)
            creds = {"username": "reader", "password": self.pw}
            url = "admin/users/" + user["id"]
            hdr = {"cookie": "cola2_sid=" + admin, "If-Match": str(user["revision"])}
            target = {"username": "reader", "password": self.pw}
            self.assertEqual(
                (
                    await c.post(
                        url + "/reset-grant",
                        json={**target, "password": "bad"},
                        headers=hdr,
                    )
                ).status_code,
                403,
            )
            r = await c.post(url + "/reset-grant", json=target, headers=hdr)
            code = r.json()["code"]
            self.assertEqual((await c.get("me")).status_code, 401)
            self.assertEqual((await c.post("sessions", json=creds)).status_code, 401)
            new = secrets.token_urlsafe(22)
            activation = {"code": code, "password": new}
            out = await asyncio.gather(
                *(c.post("activations/redeem", json=activation) for _ in range(2))
            )
            self.assertEqual(sorted(x.status_code for x in out), [200, 410])
            self.assertEqual((await c.post("sessions", json=creds)).status_code, 401)
            self.assertEqual(
                (await c.post("sessions", json={**creds, "password": new})).status_code,
                200,
            )
            self.assertNotIn(code, (await c.get("admin/audit", headers=hdr)).text)
            self.assertEqual(
                (await c.post(url + "/revoke-sessions", headers=hdr)).status_code, 412
            )

    async def test_expired_preview_and_session(self):
        async with service(self.root) as c:
            await self.admin(c)
            choice = await self.select(c)
            with patch("cola2.delivery.now", return_value=2**35):
                r = await c.post(
                    "me/deliveries",
                    json=choice,
                    headers={"Idempotency-Key": "fresh-request"},
                )
                self.assertEqual(r.status_code, 410)
            with patch("cola2.identity.now", return_value=2**35):
                self.assertEqual((await c.get("me")).status_code, 401)
            self.calls(0)
