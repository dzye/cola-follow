import json
import sqlite3
import unittest
from unittest.mock import patch

import test_foundation as base
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_center import snapshot

from cola2 import attendance
from cola2 import site_login as login
from cola2.common import now
from cola2.legacy.source_registry import ADAPTER, SITES


class Login(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin
    member = base.Foundation.member

    def test_profiles(self):
        self.assertEqual(set(login.IDENTITIES), set(SITES))
        for k, (_, host, _) in SITES.items():
            site = dict(id=k, domain=host, adapter=ADAPTER.get(k, "nexusphp"))
            self.assertIn(login.paired(site), attendance.LABELS)
            self.assertEqual(host, login.seed_sources.HOSTS[k])
            wrong = dict(site, domain="another.example")
            self.assertFalse(login.paired(wrong))
            self.assertFalse(login.binding({k: dict(site, token="x")}, wrong))

    def test_session(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE center_identity(instance);INSERT INTO center_identity VALUES('test');
        CREATE TABLE sessions(site,sealed);CREATE TABLE timetable(site,enabled);INSERT INTO timetable VALUES('colapt',1);""")
        aes = AESGCM(AESGCM.generate_key(bit_length=256))
        iv = b"0" * 12
        data = json.dumps(
            [
                dict(name="auth", value="only-local", expires=-1),
                dict(name="old", value="expired", expires=1),
            ]
        ).encode()
        db.execute(
            "INSERT INTO sessions VALUES('colapt',?)",
            (iv + aes.encrypt(iv, data, b"colapt"),),
        )
        q = dict(instance="test", key="cola", operation="seeds", ids=[12])
        with patch.object(
            login.seed_sources, "read_site", return_value={12: dict(seconds=10)}
        ) as read:
            reply = login.request_session(db, aes, q)
            read.assert_called_once_with("cola", "auth=only-local", {12})
            self.assertNotIn("only-local", str(reply))
            for change in [
                dict(instance="foreign"),
                dict(operation="claim"),
                dict(url="https://example.org"),
                dict(ids=[False]),
            ]:
                with self.assertRaises(ValueError):
                    login.request_session(db, aes, dict(q, **change))
            db.execute("UPDATE timetable SET enabled=0")
            with self.assertRaises(ValueError):
                login.request_session(db, aes, q)
            self.assertEqual(read.call_count, 1)

    async def test_admin(self):
        async with base.service(self.root) as c:
            await self.admin(c)
            response = await c.post(
                "admin/sites",
                json=dict(
                    id="cola",
                    adapter="colapt",
                    domain="www.colapt.com",
                    label="COLAPT",
                    kind="tv",
                    priority=2,
                ),
            )
            self.assertEqual(response.status_code, 201, response.text)
            state = c._transport.app.state
            receiver = state.receiver
            url = "admin/connections/cola/session"
            self.assertEqual((await c.post(url)).status_code, 409)
            data = snapshot(attendance.day_at(now()))
            data["synced"]["colapt"] = now()
            with (
                patch.object(receiver, "path", "test"),
                patch.object(receiver, "exchange", return_value=data) as op,
            ):
                receiver.sync(state.store)
                op.return_value = {"valid": True}
                result = await c.post(url)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(op.call_args.args[0]["operation"], "verify")
                self.assertTrue(
                    (await c.get("admin/connections/sites/cola")).json()["site"][
                        "session"
                    ]["ready"]
                )
                op.return_value = {"records": {"7": {"seconds": 90}}}
                self.assertEqual(
                    receiver.account(state.store, "cola", {7}), {7: {"seconds": 90}}
                )
                op.side_effect = OSError("token")
                self.assertEqual((await c.post(url)).status_code, 409)
                await self.member(c)
                self.assertEqual((await c.post(url)).status_code, 403)
