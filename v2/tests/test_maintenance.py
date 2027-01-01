"""Synthetic PT and downloader, real temporary files. No external sockets."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import test_packs as fx

from cola2 import cleanup, delivery, maintenance, refill, watches
from cola2.common import now
from cola2.legacy.clients import Problem
from cola2.legacy.metainfo import torrent_digest


class Maintenance(unittest.IsolatedAsyncioTestCase):
    admin = fx.Packs.admin
    member = fx.Packs.member
    search = fx.Packs.search
    submit = fx.Packs.submit
    records = fx.Packs.records
    qb = None
    lost = False
    rss_reads = 0
    guid = "first"

    async def asyncSetUp(self):
        patch.object(maintenance, "start", return_value=None).start()
        self.addCleanup(patch.stopall)
        await fx.Packs.asyncSetUp(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.local = Path(temp.name).resolve()
        for name in ["isolated", "refill"]:
            (self.local / name).mkdir()
            (self.local / name / ".cola2-volume").write_text(name)
        self.hub.maintenance = dict(
            allow_cleanup=True,
            allow_refill=True,
            allow_unlink=True,
            refill_directory="/refill",
            refill_volume="refill",
            media_volume="isolated",
            media_mount=str(self.local / "isolated"),
            refill_mount=str(self.local / "refill"),
        )
        self.hub.sites["blue"]["clear_hr"] = True
        self.fake.call = self.call
        self.deleted = []

    def response(self, key, url, headers):
        if "torrentrss.php" in url:
            self.rss_reads += 1
            return f"<rss><channel><ttl>60</ttl><item><title>Harbor release</title><guid>{self.guid}</guid></item></channel></rss>".encode()
        return fx.Packs.response(self, key, url, headers)

    def make(self, eps, rid=8):
        old = fx.Packs.release(self, "blue", rid, eps)
        raw = self.raw["blue", rid].replace(
            b"b" * 20, hashlib.sha1(b"x" * 12 * len(eps)).digest()
        )
        key = torrent_digest(raw)
        self.raw["blue", rid] = raw
        self.fake.media[key] = self.fake.media.pop(old)
        self.rows["blue"][rid]["hash"] = key
        return key

    def path(self, key):
        path = self.local / self.fake.tasks[key]["save_path"].lstrip("/")
        assert path.resolve().is_relative_to(self.local)
        return path

    def call(self, api, data=None, content_type=None):
        if api.startswith("app/getFreeSpaceAtPath?"):
            return b"200000000000"
        if api.startswith("torrents/export?"):
            return next(
                raw
                for raw in self.raw.values()
                if torrent_digest(raw) == api.split("=")[1]
            )
        assert (
            api == "torrents/delete"
            and content_type == "application/x-www-form-urlencoded"
        )
        params = parse_qs(data.decode())
        key = params["hashes"][0]
        self.deleted.append((key, params["deleteFiles"][0]))
        if self.lost:
            raise Problem("回执丢失")
        if params["deleteFiles"] == ["true"]:
            for f in self.path(key).iterdir():
                f.unlink()
        del self.fake.tasks[key]
        return b""

    def complete(self, key, seed=False):
        path = self.path(key)
        path.mkdir()
        row = self.fake.tasks[key]
        row.update(
            progress=1,
            amount_left=0,
            completed=row["size"],
            auto_tmm=False,
            state="stalledUP",
            seeding_time=7200,
            completion_on=now() - 3 * 86400,
        )
        for f in self.fake.entries[key]:
            f["progress"] = 1
            (path / f["name"]).write_bytes(b"x" * f["size"])
        if not seed:
            with self.store.transaction() as db:
                op = db.execute(
                    "SELECT * FROM operations WHERE hash=?", (key,)
                ).fetchone()
            delivery.reconcile(self.store, None, op, self.hub)
        return path

    def update(self, sql):
        with self.store.transaction(True) as db:
            db.execute(sql)

    async def post(self, path, body=None, code=200, rev=None):
        r = await self.c.post(
            path, json=body or {}, headers={"If-Match": str(rev)} if rev else {}
        )
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    async def get(self, path):
        r = await self.c.get(path)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def test_watch_identity_verification_and_isolation(self):
        self.make([1])
        body = dict(query="Harbor", episodes=[1], sites=["blue", "green"], verify=True)
        await self.post("me/watches", dict(body, interval=14), 422)
        wid = (await self.post("me/watches", body))["id"]
        await self.post("me/watches", dict(body, query="  HAR-BOR ", interval=90), 409)
        watches.tick(self.store, self.hub)
        self.assertEqual(self.downloads, 1)
        self.assertIn(
            "Blue 命中 1",
            (await self.get("me/tasks?kind=watch"))["items"][0]["summary"],
        )
        self.assertFalse(self.fake.actions)
        prefix = "me/watches/" + wid + "/"
        await self.post(prefix + "pause", rev=1)
        await self.post(prefix + "check", code=409, rev=2)
        await self.post(prefix + "resume", rev=2)
        await self.post(prefix + "check", rev=3)
        watches.tick(self.store, self.hub)
        self.assertEqual(
            (await self.get("me/tasks?kind=watch&trigger=manual"))["total"], 1
        )
        self.assertNotIn("Harbor", json.dumps(await self.get("system/tasks")))
        await self.member(self.c)
        self.assertFalse((await self.get("me/watches"))["items"])
        self.assertFalse((await self.get("me/tasks"))["items"])
        await self.post(prefix + "remove", code=404, rev=3)
        self.assertEqual((await self.c.get("admin/refill")).status_code, 403)
        self.assertEqual((await self.c.get("system/tasks")).status_code, 403)

    async def test_independent_channels(self):
        self.make([1, 2])
        addr = "https://green.example.org/torrentrss.php?key="
        self.hub.sites["green"].update(rss=addr + "first", rss_bt=addr + "second")
        await self.post(
            "me/watches", dict(query="Harbor", sites=["green"], episodes=[1])
        )
        watches.tick(self.store, self.hub)
        state = await self.get("me/watches")
        self.assertEqual(len(state["feeds"]), 2)
        self.assertTrue(all(f["baseline"] for f in state["feeds"]))
        self.hub.sites["green"]["rss_bt"] = addr + "changed"
        watches.tick(self.store, self.hub)
        self.assertEqual(self.rss_reads, 3)
        self.assertEqual(self.downloads, 0)

    async def test_rss_shared_ttl_rebaseline_and_order(self):
        self.make([1, 2])
        self.hub.sites["green"]["rss"] = (
            "https://green.example.org/torrentrss.php?key=secret"
        )
        for i in [1, 2]:
            await self.post(
                "me/watches",
                dict(query="Harbor", sites=["blue", "green"], episodes=[i]),
            )
        watches.tick(self.store, self.hub)
        state = await self.get("me/watches")
        self.assertTrue(state["feeds"][0]["baseline"])
        self.assertGreaterEqual(state["feeds"][0]["due"], now() + 3598)
        self.assertNotIn("secret", str(state))
        self.guid = "second"
        watches.tick(self.store, self.hub)
        self.assertEqual(self.rss_reads, 1)
        for _ in range(2):
            self.update("UPDATE feeds SET due=0")
            watches.tick(self.store, self.hub)
        self.hub.sites["green"]["rss"] += "2"
        self.guid = "third"
        watches.tick(self.store, self.hub)
        rows = (await self.get("me/tasks?trigger=event"))["items"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("Blue 命中" in x["summary"] for x in rows))
        self.assertEqual(self.downloads, 0)

    async def test_gaps_and_history_preview_conflict(self):
        self.make([1, 2, 3])
        await self.submit([1, 3], sub=True)
        sid = (await self.get("me/subscriptions"))["items"][0]["id"]
        await self.post(
            "me/watches", dict(query="Harbor", subscription=sid, sites=["blue"])
        )
        watch = (await self.get("me/watches"))["items"][0]
        self.assertNotIn("targets", watch)
        self.assertEqual(
            (await self.get("me/watches/" + watch["id"]))["targets"], [2, 4]
        )
        root = "me/cleanup/rules/" + sid + "/"
        policy = dict(days=1, latest=1, hours=3)
        data = await self.post(root + "preview", policy)
        self.assertTrue(all(i["auto"] == "未纳入历史" for i in data["items"]))
        await self.post(
            root + "save", dict(policy, history=True, preview=data["preview"]), 412
        )
        await self.post(root + "preview", dict(policy, days=3651), 422)

    async def fixture(self, eps=(1,), sub=True):
        key = self.make(list(eps))
        await self.submit(list(eps), sub=sub)
        path = self.complete(key)
        self.update("UPDATE protection SET minimum=0")
        data = await self.get("me/cleanup")
        items = {}
        for i in data["items"]:
            self.assertNotIn("path", i)
            items[i["episode"]] = await self.get("me/cleanup/" + i["id"])
        return key, path, items

    async def abandoned(self, eps=(1,)):
        key, path, items = await self.fixture(eps, sub=False)
        for item in items.values():
            self.assertEqual(
                (await self.c.delete("me/records/" + item["id"])).status_code, 200
            )
        (row,) = (await self.get("admin/reclaim"))["items"]
        self.assertEqual(row["reason"], "")
        self.assertNotIn(key, str(row))
        self.assertNotIn(str(path), str(row))
        self.assertEqual(row["size"], 12 * len(eps))
        return key, path, "admin/reclaim/" + row["id"] + "/"

    async def reclaim_token(self, root):
        p = await self.post(root + "preview")
        return dict(preview=p["preview"], expires=p["expires"])

    async def test_reclaim_last_visible_episode_and_paused_subscription(self):
        _, path, items = await self.fixture((1, 2))
        sub = "me/subscriptions/" + items[1]["sub"]
        await self.post(sub + "/pause", rev=1)
        for i in items.values():
            self.assertEqual(
                (await self.c.delete("me/records/" + i["id"])).status_code, 200
            )
        self.assertFalse((await self.get("admin/reclaim"))["items"])
        self.assertEqual(
            (await self.c.delete(sub, headers={"If-Match": "2"})).status_code, 200
        )
        (row,) = (await self.get("admin/reclaim"))["items"]
        root = "admin/reclaim/" + row["id"] + "/"
        self.update("UPDATE records SET hidden_at=NULL WHERE episode=2")
        self.assertFalse((await self.get("admin/reclaim"))["items"])
        await self.post(root + "preview", code=409)
        self.assertEqual(len(list(path.iterdir())), 2)
        self.assertFalse(self.deleted)

    async def test_reclaim_admin_only_and_rejoin(self):
        key, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        sid = self.c.cookies.get("cola2_sid")
        await self.member(self.c)
        self.assertEqual((await self.c.get("admin/reclaim")).status_code, 403)
        await self.post(root + "preview", code=403)
        await self.post(root + "confirm", body, 403)
        await self.submit([1])
        h = {"cookie": "cola2_sid=" + sid}
        self.assertEqual(
            (await self.c.post(root + "confirm", json=body, headers=h)).status_code, 409
        )
        self.assertTrue(any(path.iterdir()))
        self.assertTrue(self.fake.find(key))
        self.assertFalse(self.deleted)

    async def test_reclaim_pack_once_and_system_receipt(self):
        key, path, root = await self.abandoned((1, 2))
        body = await self.reclaim_token(root)
        await self.post(root + "confirm", {}, 422)
        await self.post(root + "confirm", dict(body, force=True), 422)
        await self.post(root + "confirm", dict(body, preview="0" * 64), 412)
        self.assertFalse(self.deleted)
        result = await self.post(root + "confirm", body)
        self.assertTrue(result["confirmed"])
        self.assertIn("已移除 24 字节", result["summary"])
        await self.post(root + "confirm", body, 409)
        self.assertEqual(self.deleted, [(key, "false")])
        self.assertFalse(any(path.iterdir()))
        self.assertFalse((await self.get("admin/reclaim"))["items"])
        self.assertEqual((await self.get("me/tasks?kind=reclaim"))["total"], 0)
        event = (await self.get("system/tasks?kind=reclaim"))["items"][0]
        self.assertEqual(event["status"], "success")
        with self.store.transaction() as db:
            self.assertEqual(
                db.execute("SELECT count(cleaned) FROM records").fetchone()[0], 2
            )
            self.assertEqual(db.execute("SELECT count(*) FROM claims").fetchone()[0], 2)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit WHERE action LIKE 'reclaim:%'"
                ).fetchone()[0],
                1,
            )

    async def test_reclaim_blocks_pins_hold_import_and_hr(self):
        _, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        for query, reset in [
            ("UPDATE records SET pinned=1", "UPDATE records SET pinned=0"),
            (
                "UPDATE records SET extended=253402300700",
                "UPDATE records SET extended=NULL",
            ),
            ("UPDATE protection SET minimum=1", "UPDATE protection SET minimum=0"),
            (
                "INSERT INTO import_jobs(id,operation,episode,binding,stage,updated,summary) SELECT 'x',operation,episode,'','publish',1,'' FROM records",
                "DELETE FROM import_jobs",
            ),
            (
                "INSERT INTO media_plans(scope,kind,title,revision,policy,enabled,minutes,since,binding) VALUES('','pipeline','p',1,'{}',1,10,1,'lab')",
                "DELETE FROM media_plans WHERE kind='pipeline'",
            ),
        ]:
            self.update(query)
            await self.post(root + "confirm", body, 409)
            self.update(reset)
        self.hub.sites["blue"]["clear_hr"] = False
        await self.post(root + "confirm", body, 409)
        self.assertTrue(any(path.iterdir()))
        self.assertFalse(self.deleted)

    async def test_reclaim_rechecks_time_file_and_context(self):
        _, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        with patch("cola2.reclaim.now", return_value=body["expires"]):
            await self.post(root + "confirm", body, 412)
        self.update("UPDATE protection SET revision=revision+1")
        await self.post(root + "confirm", body, 412)
        fresh = await self.reclaim_token(root)
        file = next(path.iterdir())
        file.write_bytes(b"q" * 12)
        await self.post(root + "confirm", fresh, 409)
        self.assertEqual(file.read_bytes(), b"q" * 12)
        self.assertFalse(self.deleted)

    async def test_reclaim_reference_during_file_check(self):
        _, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        inspect = cleanup.storage.inspect

        def rejoin(*args):
            snap = inspect(*args)
            self.update("UPDATE records SET hidden_at=NULL")
            return snap

        with patch.object(cleanup.storage, "inspect", side_effect=rejoin):
            await self.post(root + "confirm", body, 409)
        self.assertTrue(any(path.iterdir()))
        self.assertFalse(self.deleted)

    async def test_reclaim_interrupted_pack_stays_unconfirmed(self):
        key, path, root = await self.abandoned((1, 2))
        body = await self.reclaim_token(root)
        unlink = os.unlink
        calls = []

        def interrupted(name, *, dir_fd):
            calls.append(name)
            if len(calls) == 2:
                raise OSError("simulated interruption")
            unlink(name, dir_fd=dir_fd)

        with patch.object(cleanup.storage.os, "unlink", side_effect=interrupted):
            self.assertFalse((await self.post(root + "confirm", body))["confirmed"])
        cleanup.tick(self.store, self.hub)
        await self.post(root + "confirm", body, 409)
        self.assertEqual(self.deleted, [(key, "false")])
        self.assertEqual([file.name for file in path.iterdir()], calls[1:])
        self.assertEqual(
            (await self.get("system/tasks?kind=reclaim"))["items"][0]["status"],
            "unknown",
        )
        with self.store.transaction() as db:
            self.assertEqual(
                db.execute("SELECT count(cleaned) FROM records").fetchone()[0], 0
            )

    async def test_reclaim_preserves_unrelated_files_and_links(self):
        _, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        video = next(path.iterdir())
        extra = path / "unmanaged.txt"
        extra.write_bytes(b"preserve")
        await self.post(root + "confirm", body, 409)
        self.assertEqual(extra.read_bytes(), b"preserve")
        extra.unlink()
        os.link(video, self.local / "other")
        await self.post(root + "preview", code=409)
        self.assertEqual(video.read_bytes(), b"x" * 12)
        self.assertFalse(self.deleted)

    async def test_reclaim_uncertain_delete_never_repeated(self):
        key, path, root = await self.abandoned()
        body = await self.reclaim_token(root)
        self.lost = True
        with self.store.transaction() as db:
            original = db.execute("SELECT * FROM operations").fetchone()
        self.assertFalse((await self.post(root + "confirm", body))["confirmed"])
        delivery.reconcile(self.store, None, original, self.hub)
        cleanup.tick(self.store, self.hub)
        await self.post(root + "confirm", body, 409)
        self.assertIn("待核实", (await self.get("admin/reclaim"))["items"][0]["reason"])
        self.assertEqual(
            (await self.get("system/tasks?kind=reclaim"))["items"][0]["status"],
            "unknown",
        )
        del self.fake.tasks[key]
        cleanup.tick(self.store, self.hub)
        self.assertTrue((await self.get("admin/reclaim"))["items"])
        next(path.iterdir()).unlink()
        cleanup.tick(self.store, self.hub)
        self.assertFalse((await self.get("admin/reclaim"))["items"])
        self.assertEqual(self.deleted, [(key, "true")])

    async def test_protection_content_and_sharing(self):
        key, path, items = await self.fixture()
        root = "me/cleanup/" + items[1]["id"] + "/"
        file = next(path.iterdir())
        self.update("UPDATE protection SET minimum=1")
        await self.post(root + "preview", code=409)
        self.update("UPDATE protection SET minimum=0")
        good = await self.post(root + "preview")
        self.assertFalse(self.deleted)
        file.write_bytes(b"q" * 12)
        await self.post(root + "delete", dict(preview=good["preview"]), 409)
        file.write_bytes(b"x" * 12)
        os.link(file, self.local / "copy")
        await self.post(root + "preview", code=409)
        (self.local / "copy").unlink()
        self.fake.tasks[key]["tags"] = "foreign"
        await self.post(root + "preview", code=409)
        await self.member(self.c)
        await self.post(root + "preview", code=404)
        await self.submit([1])
        shared = (await self.get("me/cleanup"))["items"][0]
        self.assertFalse((await self.get("me/cleanup/" + shared["id"]))["path"])
        self.assertIn("共享", shared["reason"])
        self.assertFalse(self.deleted)

    async def test_auto_cleanup_latest_and_paused_subscription(self):
        key, path, items = await self.fixture([1, 2, 3])
        sid = items[1]["sub"]
        root = "me/cleanup/rules/" + sid + "/"
        p = dict(days=1, latest=1, hours=3, history=True)
        for h in [3, 2]:
            p.update(hours=h)
            preview = await self.post(root + "preview", p)
            await self.post(root + "save", dict(p, preview=preview["preview"]))
            if h == 3:
                cleanup.tick(self.store, self.hub)
                self.assertFalse(self.deleted)
        delayed = await self.post(
            "me/cleanup/" + items[2]["id"] + "/extend", dict(days=3)
        )
        self.assertGreaterEqual(delayed["due"], now() + 3 * 86400 - 1)
        await self.post("me/subscriptions/" + sid + "/pause", rev=1)
        cleanup.tick(self.store, self.hub)
        self.assertEqual(
            self.deleted,
            [(key, "false")],
            (await self.get("me/tasks?kind=cleanup"))["items"],
        )
        self.assertEqual(len(list(path.iterdir())), 2)
        self.assertTrue(
            next(x for x in await self.records() if x["episode"] == 1)["cleaned"]
        )
        root = "me/cleanup/" + items[2]["id"] + "/"
        preview = await self.post(root + "preview")
        await self.post(root + "delete", dict(preview=preview["preview"]))
        self.assertEqual(len(self.deleted), 1)
        self.assertEqual(len(list(path.iterdir())), 1)
        self.assertTrue(next(path.iterdir()).name.endswith("E03.mkv"))

    async def test_hidden_record_invalidates_preview_and_scheduled_cleanup(self):
        _, path, items = await self.fixture()
        rid = items[1]["id"]
        root = "me/cleanup/" + rid + "/"
        rule = "me/cleanup/rules/" + items[1]["sub"] + "/"
        policy = dict(days=1, latest=0, hours=0, history=True)
        preview = await self.post(rule + "preview", policy)
        await self.post(rule + "save", dict(policy, preview=preview["preview"]))
        old = await self.post(root + "preview")
        self.assertEqual((await self.c.delete("me/records/" + rid)).status_code, 200)
        await self.post(root + "delete", dict(preview=old["preview"]), 404)
        cleanup.tick(self.store, self.hub)
        self.assertFalse(self.deleted)
        self.assertTrue(any(path.iterdir()))
        self.assertFalse((await self.get("me/cleanup"))["items"])

    async def test_dismiss_during_final_cleanup_inspection(self):
        _, path, items = await self.fixture()
        rid = items[1]["id"]
        root = "me/cleanup/" + rid + "/"
        old = await self.post(root + "preview")
        inspect = cleanup.storage.inspect

        def dismiss(*args):
            snap = inspect(*args)
            self.update("UPDATE records SET hidden_at=1")
            return snap

        with patch.object(cleanup.storage, "inspect", side_effect=dismiss):
            await self.post(root + "delete", dict(preview=old["preview"]), 409)
        self.assertFalse(self.deleted)
        self.assertTrue(any(path.iterdir()))

    async def test_lost_delete_no_retry_and_keep_after_60(self):
        key, path, items = await self.fixture()
        root = "me/cleanup/" + items[1]["id"] + "/"
        self.lost = True
        preview = await self.post(root + "preview")
        body = dict(preview=preview["preview"])
        self.assertFalse((await self.post(root + "delete", body))["confirmed"])
        cleanup.tick(self.store, self.hub)
        await self.post(root + "delete", body, 409)
        await self.post(root + "retain", code=409)
        self.assertEqual(
            (await self.c.delete("me/records/" + items[1]["id"])).status_code, 409
        )
        self.update("UPDATE removals SET created=created-60")
        await self.post(root + "retain")
        self.assertTrue((await self.records())[0]["pinned"])
        self.assertEqual(len(self.deleted), 1)
        self.assertTrue(any(path.iterdir()))

    async def test_single_delete_and_claim_retention(self):
        key, path, items = await self.fixture()
        root = "me/cleanup/" + items[1]["id"] + "/"
        preview = await self.post(root + "preview")
        self.assertTrue(
            (await self.post(root + "delete", dict(preview=preview["preview"])))[
                "confirmed"
            ]
        )
        self.assertEqual(self.deleted, [(key, "true")])
        self.assertFalse(any(path.iterdir()))
        await self.submit([1], key="repeat-attempt", status=409)
        history = await self.get("me/tasks?kind=cleanup")
        self.assertIn("12 字节", history["items"][0]["summary"])
        self.assertFalse((await self.get("system/tasks"))["items"])

    async def policy(self, **args):
        body = dict(enabled=True, sites=["blue"], reserve_gb=0, free="only", **args)
        response = await self.c.patch(
            "admin/refill", json=body, headers={"If-Match": "1"}
        )
        self.assertEqual(response.status_code, 200, response.text)

    def round(self):
        self.update("UPDATE refill SET due=1")
        refill.tick(self.store, self.hub)

    async def test_refill_threshold_separate_and_recycle(self):
        key = self.make([1])
        self.assertFalse((await self.get("admin/refill"))["policy"]["enabled"])
        await self.policy(days=2)
        for _ in range(3):
            await self.post("admin/protection/inspect")
        self.assertEqual((await self.get("admin/refill"))["observed"], {})
        real = self.fake.add

        def added(*args, **kw):
            real(*args, **kw)
            self.fake.tasks[key]["auto_tmm"] = False

        self.fake.add = added
        self.round()
        self.round()
        self.assertFalse(self.fake.actions)
        self.round()
        self.assertEqual(len(self.fake.actions), 1, await self.get("admin/refill"))
        self.assertFalse(await self.records())
        self.assertFalse((await self.get("me/tasks"))["items"])
        result = await self.get("system/tasks?kind=refill")
        self.assertGreaterEqual(result["total"], 3)
        self.assertEqual(
            (await self.get("system/tasks?view=overview"))["attendanceToday"][
                "expected"
            ],
            0,
        )
        self.round()
        self.assertEqual(len(self.fake.actions), 1)
        path = self.complete(key, True)
        self.update("UPDATE protection SET minimum=1")
        self.round()
        self.round()
        self.assertFalse(self.deleted)
        self.fake.extra = [
            dict(self.fake.tasks[key], hash="f" * 40, save_path="/unrelated", tags="")
        ]
        self.round()
        self.assertEqual(self.deleted, [(key, "true")], await self.get("admin/refill"))
        self.assertFalse(any(path.iterdir()))
        self.assertEqual((await self.get("admin/refill/jobs"))[0]["state"], "removed")

    async def test_refill_pending_blocks_skip_and_dedup(self):
        key = self.make([1])
        await self.policy(rounds=1)
        with patch.object(self.fake, "add", side_effect=Problem("lost")) as add:
            self.round()
            self.round()
            self.assertEqual(add.call_count, 1)
            job = (await self.get("admin/refill/jobs"))[0]
            endpoint = "admin/refill/" + job["id"] + "/skip"
            await self.post(endpoint, code=409)
            self.update("UPDATE seeds SET created=created-601")
            path = self.local / "refill" / job["id"]
            path.mkdir()
            (path / "unexpected").touch()
            await self.post(endpoint, code=409)
            (path / "unexpected").unlink()
            await self.post(endpoint)
            self.round()
            self.assertEqual(add.call_count, 1)
        self.assertFalse(self.fake.tasks)
        self.assertNotIn(key, str(await self.get("system/tasks")))

    async def test_refill_fees_guard_and_zero_floor(self):
        self.make([1])
        await self.policy(rounds=1)
        self.update("UPDATE protection SET minimum=0")
        self.round()
        self.update("UPDATE protection SET minimum=1")
        item = self.rows["blue"][8]
        item["promotion_info"]["down_multiplier"] = 1
        self.round()
        item["promotion_info"]["down_multiplier"] = 0
        for hr in [1, None]:
            item["hr"] = hr
            self.round()
        item["hr"] = 0
        with patch("cola2.storage.available", return_value=0):
            self.round()
        self.assertEqual(self.downloads, 0)
        self.assertFalse(self.fake.actions)
        self.assertIn("预留空间不足", (await self.get("admin/refill"))["summary"])
        self.assertEqual(
            (await self.get("system/tasks?kind=refill&status=failed"))["total"], 1
        )

    async def test_refill_renewal_reset_and_directory_overlap(self):
        await self.policy()
        self.round()
        self.assertEqual((await self.get("admin/refill"))["observed"]["blue"], 1)
        self.update("UPDATE protection SET revision=revision+1")
        self.round()
        data = await self.get("admin/refill")
        self.assertEqual(data["observed"]["blue"], 1)
        self.hub.maintenance["refill_directory"] = "/isolated/overlap"
        r = await self.c.patch(
            "admin/refill", json=data["policy"], headers={"If-Match": "2"}
        )
        self.assertEqual(r.status_code, 409)
        self.round()
        self.assertEqual((await self.get("admin/refill"))["observed"]["blue"], 0)
        self.assertEqual(
            (
                await self.c.patch(
                    "admin/refill", json={"enabled": False}, headers={"If-Match": "2"}
                )
            ).status_code,
            200,
        )
        self.assertFalse((await self.get("admin/refill"))["policy"]["enabled"])

    async def test_cleanup_recheck_protects_latest_hard_floor_and_replaced_volume(self):
        key, path, items = await self.fixture()
        root = "me/cleanup/" + items[1]["id"] + "/"
        self.update("UPDATE protection SET minimum=1")
        healthy = dict(
            self.fake.tasks[key], hash="e" * 40, save_path="/external", tags=""
        )
        with patch.object(
            self.fake,
            "seeding_rows",
            side_effect=[[self.fake.tasks[key], healthy], [self.fake.tasks[key]]],
        ):
            result = await self.post(root + "preview", code=409)
        self.assertIn("下限", result["message"])
        self.update("UPDATE protection SET minimum=0")
        preview = await self.post(root + "preview")
        (path.parent / ".cola2-volume").write_text("wrong")
        await self.post(root + "delete", {"preview": preview["preview"]}, 409)
        self.assertFalse(self.deleted)

    async def test_partial_pack_with_shared_boundary_and_unlink_gate(self):
        key = self.make([1, 2])
        await self.submit([1], sub=True)
        folder = self.complete(key)
        self.update("UPDATE protection SET minimum=0")
        root = "me/cleanup/" + (await self.records())[0]["id"] + "/"
        self.hub.maintenance["allow_unlink"] = False
        await self.post(root + "preview", code=409)
        self.hub.maintenance["allow_unlink"] = True
        result = await self.post(root + "preview", code=409)
        self.assertIn("分块", result["message"])
        self.assertEqual(len(list(folder.iterdir())), 2)
        self.assertFalse(self.deleted)

    async def test_auto_cleanup_ignores_duplicate_episode_and_pin(self):
        key, path, items = await self.fixture()
        await self.submit([1], key="another-attempt")
        rid = items[1]["id"]
        await self.c.patch("me/records/" + rid + "/protection", json={"pinned": True})
        data = await self.get("me/cleanup")
        self.assertEqual(len(data["items"]), 2)
        for row in data["items"]:
            self.assertFalse((await self.get("me/cleanup/" + row["id"]))["path"])
            await self.post("me/cleanup/" + row["id"] + "/preview", code=409)
        self.assertFalse(self.deleted)

    async def test_watch_order_and_revoke_during_lookup(self):
        for k in ["blue", "green"]:
            fx.Packs.release(self, k, 8, [1])
        for follow in [True, False]:
            await self.post(
                "me/watches",
                dict(
                    query="Harbor",
                    sites=["green", "blue"],
                    episodes=[1],
                    followOrder=follow,
                ),
            )
        watches.tick(self.store, self.hub)
        rows = (await self.get("me/watches"))["items"]
        self.assertIn("Green 命中", rows[0]["summary"])
        self.assertIn("Blue 命中", rows[1]["summary"])
        self.update("UPDATE watches SET due=0")
        lookup = self.hub.lookup

        def changed(*args):
            self.update("UPDATE sites SET enabled=0 WHERE id='green'")
            return lookup(*args)

        with patch.object(self.hub, "lookup", side_effect=changed):
            watches.tick(self.store, self.hub)
        self.assertEqual(
            (await self.get("me/tasks?kind=watch&status=skipped"))["total"], 1
        )
        self.assertFalse(self.fake.actions)

    async def test_unhealthy_tracker_counts_as_busy_and_reserves_space(self):
        key = self.make([1])
        await self.policy(rounds=1)
        real = self.fake.add

        def add(*args, **kwargs):
            real(*args, **kwargs)
            self.fake.tasks[key]["auto_tmm"] = False

        self.fake.add = add
        self.round()
        self.assertEqual(len(self.fake.actions), 1)
        with self.store.transaction() as db:
            p = refill.settings(db)["policy"]
            guard = (2, refill.protection.settings(db), refill.snapshot(db))
        room, reserved, _ = refill.capacity(self.store, self.hub, "green", p, guard)
        self.assertEqual((room, reserved), (1, 12))
        self.complete(key, True)
        self.fake.tasks[key]["trackers"][0]["status"] = 4
        self.make([2], 9)
        self.round()
        self.assertEqual(len(self.fake.actions), 1)
        self.assertIn("在途或占用 1", (await self.get("admin/refill"))["summary"])

    async def test_system_rss_does_not_disclose_personal_watch(self):
        self.hub.sites["blue"]["rss"] = (
            "https://blue.example.org/torrentrss.php?key=secret"
        )
        await self.post(
            "me/watches", dict(query="PersonalMovie", kind="movie", sites=["demo"])
        )
        await self.post(
            "me/watches", dict(query="PersonalSeries", episodes=[1], sites=["blue"])
        )
        watches.tick(self.store, self.hub)
        system = await self.get("system/tasks?kind=rss")
        self.assertEqual(system["total"], 1)
        self.assertEqual(
            (await self.get("system/tasks?view=overview"))["attendanceToday"][
                "expected"
            ],
            0,
        )
        self.assertNotIn("Personal", str(system))
        self.assertNotIn("secret", str(system))
        self.assertEqual((await self.get("me/tasks?kind=rss"))["total"], 0)
        self.assertEqual((await self.get("me/tasks?kind=watch"))["total"], 2)


class Upgrade(unittest.TestCase):
    def test_005_to_006_preserves_prior_data_and_defaults_to_off(self):
        from cola2 import db as schema

        with tempfile.TemporaryDirectory() as root:
            store = schema.Database(Path(root))
            with patch.object(schema, "MIGRATIONS", schema.MIGRATIONS[:5]):
                store.start()
                with store.transaction(True) as db:
                    db.execute(
                        "INSERT INTO users(id,username,display,role,status,created) VALUES('u','member','','member','pending',1)"
                    )
                    db.execute(
                        "INSERT INTO operations(id,client,hash,file_index,state) VALUES('op','previous','h',0,'accepted')"
                    )
                    db.execute(
                        "INSERT INTO records(id,owner,operation,kind,work,season,episode,created,request_key,payload,pinned) VALUES('r','u','op','once','w',1,7,1,'key','payload',1)"
                    )
                store.close()
            for _ in range(2):
                store.start()
                with store.transaction() as db:
                    self.assertEqual(
                        tuple(
                            db.execute(
                                "SELECT episode,pinned,cleaned,hidden_at FROM visible_records WHERE record_seq=1"
                            ).fetchone()
                        ),
                        (7, 1, None, None),
                    )
                    self.assertFalse(refill.settings(db)["policy"]["enabled"])
                    for name in (
                        "watches",
                        "cleanup_rules",
                        "seeds",
                        "removals",
                        "maintenance_runs",
                    ):
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM " + name).fetchone()[0], 0
                        )
                store.close()
