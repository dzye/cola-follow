"""Run with the separate receiver dependencies. No site network or real browser session."""

import asyncio
import os
import secrets
import socketserver
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_foundation
from checkin import nas
from checkin.bridge import Ledger

from cola2.attendance import Client, Snapshot
from receiver import CenterScheduler, Management


class TestReceiver(unittest.TestCase):
    def test_import_receipts_with_matching_evidence_only(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            ledger = Ledger(root)
            nas.Scheduler(root, ledger)
            now = nas.clock()
            day = now.date().isoformat()
            stamp = int(now.timestamp())
            with nas.connection(ledger.path) as db:
                for site, status, checked, amount, daily in [
                    ("colapt", "claimed", stamp, None, 3),
                    ("ptsbao", "confirmed", stamp, 25, None),
                    ("bitporn", "confirmed", stamp - 86400, 70, None),
                    ("retrotoon", "uncertain", stamp, None, None),
                ]:
                    db.execute("INSERT INTO execution VALUES(?,?,?)", (site, day, status))
                    db.execute(
                        "INSERT INTO visits VALUES(?,?,?,?,NULL,?)",
                        (site, "claimed" if site == "retrotoon" else status, checked, amount, daily),
                    )
            for _ in range(2):
                scheduler = CenterScheduler(root, ledger)
                events = {r["site"]: r for r in scheduler.manage({})["events"]}
                self.assertEqual(events["colapt"]["daily"], 3)
                self.assertEqual(events["ptsbao"]["amount"], 25)
                self.assertIsNone(events["bitporn"]["amount"])
                self.assertIsNone(events["retrotoon"]["finished"])
                self.assertEqual(events["retrotoon"]["result"], "uncertain")

    def test_admin_to_receiver(self):
        with TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            scheduler = CenterScheduler(root, Ledger(root))
            plan = {s: dict(enabled=s == "ptsbao", time="09:00") for s in nas.SITES}
            scheduler.dispatch(dict(op="plan", plan=plan), os.urandom(12))
            scheduler.dispatch(
                dict(
                    op="session",
                    site="ptsbao",
                    items=[
                        dict(
                            name="id",
                            value="private-fixture",
                            httpOnly=True,
                            expires=-1,
                        )
                    ],
                ),
                os.urandom(12),
            )
            sock = str(root / "management.sock")
            with (
                socketserver.UnixStreamServer(sock, Management) as server,
                patch.dict(os.environ, COLA2_ATTENDANCE_SOCKET=sock),
            ):
                server.scheduler = scheduler
                os.chmod(sock, 0o600)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    asyncio.run(self.admin_flow(root / "isolated", scheduler))
                finally:
                    server.shutdown()
                    thread.join()

    async def admin_flow(self, path, scheduler):
        async with test_foundation.service(path) as c:
            auth = dict(username="owner", password=secrets.token_urlsafe(24))
            setup = await c.post(
                "bootstrap/claim",
                json=dict(**auth, code=(path / "setup-code").read_text().strip()),
            )
            self.assertEqual(setup.status_code, 201)
            self.assertEqual((await c.post("sessions", json=auth)).status_code, 200)
            sync = await c.post("system/attendance/sync")
            self.assertEqual(sync.status_code, 200)
            version = sync.json()["revision"]
            update = dict(
                headers={"If-Match": str(version)},
                json=dict(enabled=False, time="10:30"),
            )
            response = await c.patch("system/attendance/ptsbao", **update)
            self.assertEqual(response.status_code, 200)
            self.assertGreater(response.json()["revision"], version)
            self.assertEqual(
                (await c.patch("system/attendance/ptsbao", **update)).status_code, 412
            )
            actual = scheduler.manage({})
            self.assertNotIn("ptsbao", actual["synced"])
            self.assertEqual(actual["plan"]["ptsbao"], update["json"])
            self.assertFalse(any(e["started"] for e in actual["events"]))
            result = await c.get("system/tasks?view=plans")
            self.assertNotIn("private-fixture", result.text)
            self.assertTrue(result.json()["receiver"]["online"])
            row = next(p for p in result.json()["plans"] if p["id"] == "ptsbao")
            self.assertFalse(row["enabled"])
            self.assertIsNone(row["synced"])

    def test_before_and_after_due(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            scheduler = CenterScheduler(root, Ledger(root))
            plan = {site: dict(enabled=True, time="12:00") for site in nas.SITES}
            moment = nas.clock().replace(hour=10, minute=0)
            with patch.object(nas, "clock", return_value=moment):
                scheduler.dispatch(dict(op="plan", plan=plan), os.urandom(12))
                first = scheduler.manage({})
                settings = scheduler.manage(
                    dict(
                        site="lemonhd",
                        instance=first["instance"],
                        revision=first["revision"],
                        time="13:00",
                        enabled=False,
                    )
                )
                self.assertEqual(len(settings["events"]), len(nas.SITES) - 1)
                with self.assertRaises(ValueError):
                    scheduler.dispatch(
                        dict(
                            op="session",
                            site="lemonhd",
                            items=[
                                dict(name="id", value="test", httpOnly=True, expires=-1)
                            ],
                        ),
                        os.urandom(12),
                    )
            with patch.object(nas, "clock", return_value=moment.replace(hour=14)):
                final = scheduler.manage(
                    dict(
                        site="lunacd",
                        instance=settings["instance"],
                        revision=settings["revision"],
                        time="14:30",
                        enabled=False,
                    )
                )
                self.assertEqual(len(final["events"]), len(nas.SITES) - 1)
                self.assertTrue(all(e["at"] == "12:00" for e in final["events"]))
                scheduler.tick()
                self.assertEqual(len(scheduler.manage({})["events"]), len(nas.SITES) - 1)

    def test_clock(self):
        with TemporaryDirectory(
            dir="/private/tmp" if Path("/private/tmp").exists() else None
        ) as folder:
            root = Path(folder)
            scheduler = CenterScheduler(root, Ledger(root))
            client = Client()
            client.path = str(root / "api.sock")
            with socketserver.UnixStreamServer(client.path, Management) as server:
                os.chmod(client.path, 0o600)
                server.scheduler = scheduler
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    self.exercise(scheduler, client, root)
                finally:
                    server.shutdown()
                    thread.join()

    def exercise(self, scheduler, client, root):
        plan = {site: dict(enabled=True, time="00:00") for site in nas.SITES}
        scheduler.dispatch(dict(op="plan", plan=plan), os.urandom(12))
        for site in nas.SITES:
            scheduler.dispatch(
                dict(
                    op="session",
                    site=site,
                    items=[
                        dict(
                            name="id",
                            value="private-fixture",
                            httpOnly=True,
                            expires=-1,
                        )
                    ],
                ),
                os.urandom(12),
            )
        called = []

        def fake(engine, site, *args):
            called.append(site)
            if site == "lunacd":
                raise OSError("private-fixture")
            return "claimed"

        with (
            patch("checkin.direct.check", side_effect=fake),
            patch("checkin.http_api.check", side_effect=fake),
        ):
            scheduler.tick()
            scheduler.tick()
            CenterScheduler(root, Ledger(root)).tick()
        self.assertEqual(sorted(called), sorted(nas.SITES))
        info = Snapshot.model_validate(client.exchange({}))
        self.assertEqual(len(info.events), len(nas.SITES))
        self.assertNotIn("private-fixture", str(info))
        self.assertEqual(
            next(e for e in info.events if e.site == "lunacd").result, "error"
        )
        cmd = dict(
            site="lunacd",
            instance=info.instance,
            revision=info.revision,
            time="23:59",
            enabled=False,
        )
        self.assertTrue(client.exchange(dict(cmd, instance="another"))["conflict"])
        after = Snapshot.model_validate(client.exchange(cmd))
        self.assertNotIn("lunacd", after.synced)
        self.assertFalse(after.plan["lunacd"].enabled)
        self.assertEqual(len(after.events), len(nas.SITES))
        self.assertTrue(all(e.at == "00:00" for e in after.events))
        self.assertTrue(client.exchange(cmd)["conflict"])
        self.assertEqual(len(called), len(nas.SITES))
        self.assertEqual(len(after.synced), len(nas.SITES) - 1)


if __name__ == "__main__":
    unittest.main()
