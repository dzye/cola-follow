"""Network-free integration through the v2 HTTP API and an instrumented qB."""

import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import test_sources as fx

from cola2 import delivery, packs, subscriptions
from cola2.db import Database
from cola2.legacy.clients import Problem
from cola2.legacy.metainfo import torrent_digest


class Downloader:
    version = (5, 1)
    broken = False
    late = False
    lost = False

    def __init__(self):
        self.tasks = {}
        self.entries = {}
        self.media = {}
        self.actions = []
        self.extra = []

    def login(self):
        pass

    def find(self, key):
        return self.tasks.get(key)

    def files(self, key):
        return [dict(f) for f in self.entries[key]]

    def add(self, raw, path, stopped, tag, keep_seeding):
        key = torrent_digest(raw)
        assert key not in self.tasks and keep_seeding
        station, files = self.media[key]
        size = sum(f["size"] for f in files)
        self.actions.append(("add", key, stopped))
        self.tasks[key] = dict(
            hash=key,
            tags=tag,
            save_path=path,
            added_on=int(time.time()),
            state="stoppedDL" if stopped else "stalledDL",
            total_size=size,
            size=size,
            amount_left=size,
            downloaded=0,
            completed=0,
            uploaded=0,
            progress=0,
            dlspeed=0,
            upspeed=0,
            num_seeds=0,
            num_leechs=0,
            trackers=[
                dict(url="https://" + station + ".example.org/announce", status=2)
            ],
        )
        self.entries[key] = [
            dict(f, index=i, priority=1, progress=0)
            for i, f in enumerate(reversed(files))
        ]

    def set_file_priority(self, key, ids, priority):
        row = self.find(key)
        assert row["state"] == "stoppedDL" and priority == 0
        if self.broken:
            return
        for i in ids:
            self.entries[key][i]["priority"] = priority
        row["size"] = row["amount_left"] = sum(
            f["size"] for f in self.files(key) if f["priority"]
        )

    def rename_file(self, key, old, new):
        assert self.find(key)["state"] == "stoppedDL"
        next(f for f in self.entries[key] if f["name"] == old)["name"] = new

    def stop(self, key):
        self.actions.append(("stop", key))
        row = self.find(key)
        row["state"] = "stoppedDL"
        if self.late:
            row["downloaded"] = 1

    def start(self, key):
        self.actions.append(("start", key))
        self.find(key)["state"] = "stalledDL"
        if self.lost:
            raise Problem("启动回执丢失")

    def seeding_rows(self):
        return [*self.tasks.values(), *self.extra]


class Packs(unittest.IsolatedAsyncioTestCase):
    admin = fx.Migration.admin
    member = fx.Migration.member
    search = fx.Migration.search
    qb = None

    async def asyncSetUp(self):
        await fx.Migration.asyncSetUp(self)
        fx.Migration.connectors(self)
        self.fake = self.hub.qb = Downloader()
        self.store = Database(self.root)
        self.c = await self.enterAsyncContext(fx.base.service(self.root, hub=self.hub))
        await self.admin(self.c)
        self.rows = {"blue": {}, "green": {}}
        self.release_episodes = {}
        self.raw = {}
        for priority, k in enumerate(self.rows, 1):
            res = await self.c.post(
                "admin/sites",
                json=dict(fx.config(k, priority), packs="partial", handoff=True),
            )
            self.assertEqual(res.status_code, 201, res.text)

    def release(self, k, rid, eps, hr=0, bare=False, size=12):
        files = [dict(name=f"Harbor.S01E{ep:02d}.1080p.mkv", size=size) for ep in eps]
        count = len(files)
        if count == 1:
            name = files[0]["name"][:-4]
            layout = {b"name": files[0]["name"].encode(), b"length": size}
        else:
            name = (
                "Harbor.S01.Complete.1080p"
                if bare
                else f"Harbor.S01E{eps[0]:02d}-E{eps[-1]:02d}.1080p"
            )
            layout = {
                b"name": b"Harbor.S01",
                b"files": [
                    {b"path": [f["name"].encode()], b"length": size} for f in files
                ],
            }
        raw = fx.encode(
            {
                b"announce": f"https://{k}.example.org/announce".encode(),
                b"info": {
                    **layout,
                    b"piece length": 16384,
                    b"pieces": k[0].encode() * 20,
                    b"private": 1,
                },
            }
        )
        key = torrent_digest(raw)
        self.fake.media[key] = k, files
        self.release_episodes[k, name] = set(eps)
        self.raw[k, rid] = raw
        self.rows[k][rid] = dict(
            id=rid,
            name=name,
            size=count * size,
            hash=key,
            numfiles=count,
            category=402,
            seeders=8,
            hr=hr,
            promotion_info=dict(down_multiplier=0),
        )
        return key

    def response(self, key, url, headers):
        parts = urlsplit(url)
        assert parts.hostname == key + ".example.org"
        if parts.path == "/download.php":
            self.downloads += 1
            return self.raw[key, int(parts.query.split("=")[-1])]
        if "/detail/" in parts.path:
            rid = int(parts.path.split("/")[-1])
            data = dict(
                self.rows[key][rid],
                download_url=f"https://{parts.hostname}/download.php?downhash={rid}",
            )
        else:
            data = list(self.rows[key].values())
        return json.dumps(
            dict(ret=0, data=dict(data=data, meta=dict(last_page=1)))
        ).encode()

    async def submit(
        self, eps, key="first-attempt", sub=False, status=200, site="Blue", **kwargs
    ):
        items = (await self.search(self.c))["items"]
        item = next(
            i
            for i in items
            if i["label"] == site
            and set(eps) <= self.release_episodes[site.lower(), i["release"]]
        )
        r = await self.c.post("resource-verifications", json=dict(work=item["id"]))
        self.assertEqual(r.status_code, 200, r.text)
        body = dict(
            verificationId=r.json()["verificationId"],
            episode=eps[0],
            episodes=eps,
            **kwargs,
        )
        r = await self.c.post(
            "me/subscriptions" if sub else "me/deliveries",
            json=body,
            headers={"Idempotency-Key": key},
        )
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def records(self):
        rows = (await self.c.get("me/records")).json()["items"]
        details = []
        for row in rows:
            response = await self.c.get("me/records/" + row["id"])
            self.assertEqual(response.status_code, 200, response.text)
            details.append(response.json())
        return details

    async def test_external_pause_sync_never_restarts(self):
        key = self.release("blue", 8, [1, 2])
        await self.submit([2])
        before = list(self.fake.actions)
        row = self.fake.find(key)
        self.fake.entries[key][0]["progress"] = 0.45
        for state, expected in [
            ("stoppedDL", "paused"),
            ("checkingDL", "checking"),
            ("missingFiles", "missing"),
            ("downloading", "downloading"),
        ]:
            row["state"] = state
            with patch(
                "cola2.delivery.now",
                return_value=int(time.time()) + 61 * (len(before) + 1),
            ):
                with self.store.transaction(True) as db:
                    db.execute("UPDATE operations SET checked=NULL")
                delivery.sync_transfers(self.store, self.hub, None)
            (record,) = await self.records()
            self.assertEqual(record["transfer"], expected)
            self.assertEqual(
                record["progress"], None if state == "missingFiles" else 0.45
            )
        self.assertEqual(before, self.fake.actions)
        self.assertEqual(
            (
                await self.c.get(
                    "me/tasks/detail?runKind=delivery&runId=" + record["id"]
                )
            ).json()["items"][0]["progress"],
            0.45,
        )

    async def test_overlap_bare_pack_and_reversed_indices(self):
        k = self.release("blue", 8, [1, 2, 3, 4], bare=True)
        a = await self.submit([2, 4])
        self.assertEqual(a["state"], "accepted")
        self.assertEqual([f["priority"] for f in self.fake.files(k)], [1, 0, 1, 0])
        self.fake.entries[k][0]["progress"] = 0.7
        await self.c.post("me/records/" + a["id"] + "/reconcile")
        self.assertEqual(
            {r["episode"]: r["progress"] for r in await self.records()}, {2: 0, 4: 0.7}
        )
        await self.member(self.c)
        self.assertEqual(
            (
                await self.c.patch(
                    "me/records/" + a["id"] + "/protection", json={"pinned": True}
                )
            ).status_code,
            404,
        )
        await self.submit([4])
        await self.submit([3], "same-hash", status=409)
        self.assertEqual(len(self.fake.tasks), 1)
        g = self.release("green", 8, [3, 4])
        await self.submit([3, 4], "other-hash", site="Green")
        self.assertEqual([f["priority"] for f in self.fake.files(g)], [0, 1])
        self.assertEqual({r["episode"] for r in await self.records()}, {3, 4})

    async def test_configure_failure_only_owner_can_resume(self):
        k = self.release("blue", 8, [1, 2])
        self.fake.broken = True
        with patch.object(packs.time, "sleep"):
            r = await self.submit([2])
        path = "me/records/" + r["id"]
        self.assertEqual(r["phase"], "configuring")
        self.assertEqual(self.fake.actions, [("add", k, True)])
        cookie = dict(self.c.cookies)
        await self.member(self.c)
        other = await self.submit([2])
        self.assertEqual(
            (await self.c.post("me/records/" + other["id"] + "/continue")).status_code,
            409,
        )
        self.c.cookies.clear()
        self.c.cookies.update(cookie)
        self.fake.broken = False
        self.assertEqual(
            (await self.c.post(path + "/reconcile")).json()["state"], "unknown"
        )
        self.assertEqual(
            (await self.c.post(path + "/continue")).json()["state"], "accepted"
        )
        self.assertEqual((await self.c.post(path + "/continue")).status_code, 409)
        self.assertEqual(self.fake.actions, [("add", k, True), ("start", k)])

    async def test_hr_requires_whole(self):
        self.release("blue", 8, [1, 2], hr=1)
        await self.submit([1], status=409)
        await self.submit([1, 2], sub=True, status=409)
        self.assertFalse(self.fake.tasks)
        self.assertEqual((await self.submit([1, 2]))["hr"], 1)

    async def check(self, delta):
        with patch("cola2.switching.now", return_value=self.ts + delta):
            r = await self.c.post(self.path + "/check", headers={"If-Match": "1"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def follow(self, minimum=0, **scope):
        self.ts = int(time.time())
        res = await self.c.patch(
            "admin/protection",
            json=dict(
                minimum=minimum, minutes=1, observations=2, limit_count=2, cooldown=6
            ),
            headers={"If-Match": "1"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.first = self.release("blue", 8, [1])
        await self.submit(
            [1],
            sub=True,
            multi=not scope,
            automatic=True,
            switch=True,
            interval=15,
            **scope,
        )
        sub = (await self.c.get("me/subscriptions")).json()["items"][0]
        self.path = "me/subscriptions/" + sub["id"]
        self.assertEqual(sub["interval"], 15)
        self.old = self.release("blue", 9, [2, 3])
        with self.store.transaction(True) as db:
            db.execute("UPDATE subscriptions SET due=0")
        subscriptions.tick(self.store, self.hub, None)
        self.assertEqual(
            len(await self.records()), 3, (await self.c.get("me/checks")).text
        )
        self.assertEqual(len(self.fake.tasks), 2)
        self.new = self.release("green", 9, [2, 3])
        await self.check(0)

    async def test_custom_series_order(self):
        from cola2.subscriptions import ordered_sites

        with patch.object(
            self.hub.library,
            "lookup",
            return_value=[
                dict(id=11, type="tv", title="Harbor", original="", date="", poster="")
            ],
        ):
            hits = await self.c.post("me/series/search", json={"query": "Harbor"})
        body = dict(
            candidate=hits.json()[0]["candidate"], sources={"green": 1, "blue": 1}
        )
        result = await self.c.post("me/series", json=body)
        self.assertEqual(result.status_code, 201, result.text)
        path = "me/subscriptions/" + result.json()["id"]
        sub = (await self.c.get(path)).json()
        self.assertEqual(sub["sources"], ["green", "blue"])
        rows = [{"id": key} for key in ("blue", "other", "green")]
        self.assertEqual(ordered_sites(rows, sub), [rows[2], rows[0]])
        self.path = path
        self.ts = int(time.time())
        with patch("cola2.subscriptions.releases", return_value=[]) as fetch:
            await self.check(0)
            self.assertEqual(
                [call.args[4]["id"] for call in fetch.call_args_list], ["green", "blue"]
            )
        changed = await self.c.patch(
            path,
            headers={"If-Match": str(sub["revision"])},
            json=dict(
                start=1,
                automatic=False,
                sourceMode="custom",
                sources={"blue": 1, "green": 1},
            ),
        )
        self.assertTrue(changed.is_success, changed.text)
        self.assertEqual((await self.c.get(path)).json()["sources"], ["blue", "green"])

    async def test_series_candidate_scope(self):
        with patch.object(
            self.hub.library,
            "lookup",
            return_value=[dict(id=11, type="tv", title="Harbor", original="", date="")],
        ):
            hits = await self.c.post("me/series/search", json={"query": "Harbor"})
        body = {"candidate": hits.json()[0]["candidate"], "kind": "anime", "season": 2}
        self.assertEqual(
            (await self.c.post("me/series", json={**body, "start": 0})).status_code, 422
        )
        self.assertEqual((await self.c.post("me/series", json=body)).status_code, 201)
        self.assertEqual((await self.c.post("me/series", json=body)).status_code, 409)
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM subscriptions").fetchone()
            self.assertEqual(row["season"], 2)
            self.assertEqual(row["start"], 1)
            self.assertTrue(row["due"])
        self.assertFalse(self.fake.tasks)

    async def test_advance_series(self):
        self.ts = int(time.time())
        self.hub.media["tmdb"] = "fixture"
        with patch.object(
            self.hub.library,
            "load",
            return_value={
                "results": [{"id": 5, "name": "Harbor", "first_air_date": "2024-01-01"}]
            },
        ):

            async def create():
                hits = await self.c.post("me/series/search", json={"query": "Harbor"})
                self.assertEqual(hits.status_code, 200, hits.text)
                return await self.c.post(
                    "me/series",
                    json={"candidate": hits.json()[0]["candidate"], "start": 2},
                )

            r = await create()
            self.assertEqual(r.status_code, 201, r.text)
            self.path = "me/subscriptions/" + r.json()["id"]
            self.assertEqual((await create()).status_code, 409)
            sub = (await self.c.get("me/subscriptions")).json()["items"][0]
            self.assertTrue(sub["automatic"])
            self.assertNotIn("sources", sub)
            sub = (await self.c.get("me/subscriptions/" + sub["id"])).json()
            self.assertEqual(sub["sourceMode"], "global")
            self.assertEqual(sub["metadata"]["title"], "Harbor")
            self.assertEqual((await self.check(0))["added"], 0)
            self.assertFalse(self.fake.tasks)
            self.release("blue", 8, [1, 2])
            self.release("green", 9, [2, 3])
            from cola2 import subscriptions

            with patch.object(
                self.hub.library,
                "lookup",
                return_value=[
                    dict(id=i, title="Harbor", original="", date="") for i in (5, 6)
                ],
            ):
                self.assertEqual((await self.check(0))["added"], 0)
                self.assertFalse(self.fake.tasks)
            with self.store.transaction(True) as db:
                db.execute("UPDATE subscriptions SET due=1")
            subscriptions.tick(self.store, self.hub, None)
            self.assertEqual(
                {x["episode"]: x["site"] for x in await self.records()},
                {2: "Blue", 3: "Green"},
            )
            self.assertEqual((await self.check(130))["added"], 0)

    async def test_global_named_handoff(self):
        await self.follow(sourceMode="global")
        await self.check(58)
        result = await self.check(61)
        self.assertIn("已跨站换源", result["summary"])
        self.assertEqual(self.fake.files(self.first)[0]["name"], "Harbor - S01E01.mkv")
        for key in (self.old, self.new):
            self.assertEqual(
                sorted(f["name"] for f in self.fake.files(key)),
                ["Harbor - S01E02.mkv", "Harbor - S01E03.mkv"],
            )

    async def test_restore_only_proven_additions(self):
        from cola2.connectors import Hub

        self.release("blue", 8, [1])
        await self.submit(
            [1], sub=True, automatic=True, sourceMode="custom", sources={"blue": 1}
        )
        h = self.hub
        with self.store.transaction(True) as db:
            sub = db.execute("SELECT * FROM subscriptions").fetchone()
            policy = json.loads(sub["policy"])
            self.assertTrue(policy["version"].startswith("follow:"))

            def changed(key):
                sites = {**h.sites, key: dict(h.sites[key], token="changed")}
                other = Hub(sites=sites)
                other.client = h.client
                return other

            self.assertTrue(changed("green").accepts_follow(policy))
            self.assertFalse(changed("blue").accepts_follow(policy))
            self.assertFalse(Hub(sites=h.sites).accepts_follow(policy))
            old = h.binding_version(["blue"])
            policy.update(version=old, restored=True)
            policy.pop("sourceMode")
            db.execute(
                "UPDATE subscriptions SET policy=?,summary=?,due=?",
                (
                    json.dumps(policy),
                    "接入配置已变化，请重新核验并订阅",
                    int(time.time()) + 1800,
                ),
            )
        subscriptions.restore_bindings(self.store, h)
        self.assertFalse(h.accepts_follow(policy))
        h.applied["site:green"] = 1
        with self.store.transaction(True) as db:
            db.execute(
                "INSERT INTO audit(actor,target,action,at,request_id) VALUES(?,?,?,?,?)",
                (
                    sub["owner"],
                    sub["owner"],
                    "connection-save-site:green",
                    int(time.time()),
                    "added",
                ),
            )
        subscriptions.restore_bindings(self.store, h)
        self.assertTrue(h.accepts_follow(policy))
        self.assertFalse(h.accepts_follow(dict(policy, version="unknown")))
        self.assertFalse(h.accepts_follow(dict(policy, sources={"green": 1})))
        with self.store.transaction(True) as db:
            row = db.execute("SELECT * FROM subscriptions").fetchone()
            self.assertEqual(json.loads(row["policy"]), policy)
            self.assertLessEqual(row["due"], int(time.time()) + 120)
            self.assertEqual(row["start"], sub["start"])
            db.execute("UPDATE subscriptions SET due=0")
        subscriptions.tick(self.store, h, None)
        self.assertEqual(len(self.fake.tasks), 1)
        with self.store.transaction() as db:
            self.assertNotIn(
                "接入配置已变化",
                db.execute("SELECT summary FROM subscriptions").fetchone()[0],
            )
        for key in ("green", "blue"):
            other = changed(key)
            other.base_config = {}
            other.applied = {}
            subscriptions.restore_bindings(self.store, other)
            self.assertEqual(other.accepts_follow(policy), key == "green")

    async def test_global_priority_and_custom_scope(self):
        first = self.release("blue", 8, [1])
        await self.submit([1], sub=True, sourceMode="global")
        self.ts = int(time.time())

        async def current():
            row = (await self.c.get("me/subscriptions")).json()["items"][0]
            return (await self.c.get("me/subscriptions/" + row["id"])).json()

        sub = await current()
        self.path = "me/subscriptions/" + sub["id"]
        self.assertEqual(sub["sourceMode"], "global")
        self.assertEqual(sub["sources"], ["blue", "green"])
        r = await self.c.patch(
            "admin/sites/blue",
            json=dict(label="Blue", priority=4),
            headers={"If-Match": "1"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((await current())["sources"], ["green", "blue"])
        self.release("blue", 9, [2, 3])
        green = self.release("green", 9, [2])
        self.assertEqual((await self.check(0))["added"], 2)
        self.assertEqual(
            {x["episode"]: x["site"] for x in await self.records()},
            {1: "Blue", 2: "Green", 3: "Blue"},
        )
        self.assertEqual(self.fake.files(first)[0]["name"], "Harbor - S01E01.mkv")
        self.assertEqual(self.fake.files(green)[0]["name"], "Harbor - S01E02.mkv")
        self.assertEqual((await self.check(65))["added"], 0)
        r = await self.c.patch(
            self.path,
            json=dict(
                sourceMode="custom", sources={"blue": 2}, start=1, automatic=False
            ),
            headers={"If-Match": "1"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((await current())["sources"], ["blue"])
        self.assertEqual((await current())["sourceMode"], "custom")
        r = await self.c.patch(
            self.path,
            json=dict(sourceMode="global", start=1, automatic=False),
            headers={"If-Match": "2"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((await current())["sources"], ["green", "blue"])

    async def test_scheduled_pack_and_handoff(self):
        await self.follow()
        await self.check(58)
        self.assertNotIn(self.new, self.fake.tasks)
        r = await self.check(61)
        self.assertIn("已跨站换源", r["summary"])
        self.assertEqual(
            self.fake.actions[-3:],
            [("add", self.new, True), ("stop", self.old), ("start", self.new)],
        )
        self.assertEqual(self.fake.find(self.old)["state"], "stoppedDL")
        self.assertEqual(self.fake.find(self.first)["state"], "stalledDL")
        self.assertEqual(
            {r["episode"]: r["site"] for r in await self.records()},
            {1: "Blue", 2: "Green", 3: "Green"},
        )

    async def test_late_transfer_restores_old(self):
        await self.follow()
        self.fake.late = True
        await self.check(65)
        self.assertEqual(self.fake.actions[-1], ("start", self.old))
        self.assertTrue(
            all(r["transferred"] for r in await self.records() if r["episode"] > 1)
        )
        self.assertEqual(self.fake.find(self.new)["state"], "stoppedDL")
        self.assertEqual({r["site"] for r in await self.records()}, {"Blue"})

    async def test_ambiguous_start_blocks_both(self):
        await self.follow()
        self.fake.lost = True
        await self.check(65)
        actions = list(self.fake.actions)
        await self.check(140)
        self.assertEqual(actions, self.fake.actions)
        self.assertEqual(
            {r["state"] for r in await self.records() if r["episode"] != 1}, {"unknown"}
        )

    async def test_pin_and_history_protect(self):
        await self.follow()
        rid = next(r["id"] for r in await self.records() if r["episode"] == 2)
        path = f"me/records/{rid}/protection"
        await self.c.patch(path, json={"pinned": True})
        await self.check(65)
        await self.c.patch(path, json={"pinned": False})
        self.fake.find(self.old)["uploaded"] = 1
        await self.check(130)
        self.fake.find(self.old)["uploaded"] = 0
        await self.check(195)
        await self.check(260)
        self.assertNotIn(self.new, self.fake.tasks)

    async def test_floor_and_tracker_health(self):
        await self.follow(minimum=2)
        tracker = dict(url="https://blue.example.org/announce?secret", status=2)
        self.fake.extra = [
            dict(
                hash=str(i) * 40,
                total_size=1024,
                completed=1024,
                progress=1,
                state=state,
                amount_left=0,
                trackers=[tracker, tracker] if i != 3 else [dict(tracker, status=4)],
            )
            for i, state in enumerate(["stalledUP", "queuedUP", "uploading"], 1)
        ]
        r = await self.c.post("admin/protection/inspect")
        self.assertNotIn("secret", r.text)
        row = next(s for s in r.json()["items"] if s["id"] == "blue")
        self.assertEqual((row["seeding"], row["healthy"], row["gap"]), (2, 1, 1))
        await self.check(65)
        self.assertFalse(any(a[0] == "stop" for a in self.fake.actions))
        await self.member(self.c)
        self.assertEqual(
            (await self.c.post("admin/protection/inspect")).status_code, 403
        )

    async def test_selected_files_complete_do_not_cover_seeding_floor(self):
        await self.follow(minimum=1)
        partial = dict(
            hash="a" * 40,
            state="stalledUP",
            progress=1,
            amount_left=0,
            size=127066298,
            completed=127066298,
            total_size=262594746,
            trackers=[dict(url="https://blue.example.org/announce", status=2)],
        )
        missing = dict(partial, hash="b" * 40)
        del missing["total_size"], missing["completed"]
        self.fake.extra = [
            partial,
            missing,
            dict(partial, hash="c" * 40, total_size=0, completed=0),
        ]
        result = (await self.c.post("admin/protection/inspect")).json()
        row = next(s for s in result["items"] if s["id"] == "blue")
        self.assertEqual((row["seeding"], row["healthy"], row["gap"]), (0, 0, 1))
        check = await self.check(65)
        self.assertIn("做种数不足", check["summary"])
        self.assertFalse(any(a[0] == "stop" for a in self.fake.actions))
        self.assertNotIn(self.new, self.fake.tasks)

    async def test_shared_pack_never_stops(self):
        await self.follow()
        cookie = dict(self.c.cookies)
        await self.member(self.c)
        await self.submit([2])
        self.assertEqual(len(await self.records()), 1)
        self.c.cookies.clear()
        self.c.cookies.update(cookie)
        await self.check(65)
        await self.check(130)
        self.assertNotIn(self.new, self.fake.tasks)
        self.assertEqual(self.fake.find(self.old)["state"], "stalledDL")

    async def test_switch_requires_proof_and_both_site_grants(self):
        await self.follow()
        self.new = self.release("green", 9, [2, 3], size=13)
        await self.check(65)
        self.assertNotIn(self.new, self.fake.tasks)
        self.new = self.release("green", 9, [2, 3], hr=1)
        await self.check(70)
        self.assertNotIn(self.new, self.fake.tasks)
        self.new = self.release("green", 9, [2, 3])
        res = await self.c.patch(
            "admin/sites/green",
            json=dict(label="Green", priority=2, handoff=False),
            headers={"If-Match": "1"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        await self.check(135)
        self.assertNotIn(self.new, self.fake.tasks)
        res = await self.c.patch(
            self.path,
            json=dict(
                automatic=True, start=1, switch=True, sources=dict(blue=1, green=2)
            ),
            headers={"If-Match": "1"},
        )
        self.assertEqual(res.status_code, 422, res.text)

    async def test_first_site_fills_gaps_then_other_site(self):
        self.release("blue", 8, [1])
        self.release("green", 8, [3])
        await self.submit([3], site="Green")
        await self.submit([1], sub=True, multi=True)
        self.ts = int(time.time())
        self.path = (
            "me/subscriptions/"
            + (await self.c.get("me/subscriptions")).json()["items"][0]["id"]
        )
        key = self.release("blue", 9, [1, 2, 3, 4])
        self.release("green", 9, [5])
        self.assertEqual((await self.check(0))["added"], 3)
        self.assertEqual([f["priority"] for f in self.fake.files(key)], [1, 0, 1, 0])
        self.assertEqual(
            {r["episode"]: r["site"] for r in await self.records()},
            {1: "Blue", 2: "Blue", 3: "Green", 4: "Blue", 5: "Green"},
        )
        fetched = self.downloads
        self.assertEqual((await self.check(65))["added"], 0)
        self.assertEqual(self.downloads, fetched)
        self.assertEqual(
            subscriptions.priorities(range(1, 41)), set(range(1, 30)) | {40}
        )

    async def test_invalid_manifest_never_starts(self):
        self.release("blue", 8, [1, 2, 2, 3])
        row = (await self.search(self.c))["items"][0]
        r = await self.c.post("resource-verifications", json={"work": row["id"]})
        self.assertIn(r.status_code, (409, 422, 502))
        self.assertFalse(self.fake.actions)

    async def test_lost_pack_start_receipt_is_reconciled_without_retry(self):
        self.release("blue", 8, [1, 2])
        self.fake.lost = True
        r = await self.submit([1, 2], sub=True, automatic=True)
        self.assertEqual(r["phase"], "starting")
        self.assertFalse(r["canResume"])
        self.assertEqual(r["state"], "unknown")
        self.ts = int(time.time())
        self.path = (
            "me/subscriptions/"
            + (await self.c.get("me/subscriptions")).json()["items"][0]["id"]
        )
        self.fake.lost = False
        await self.check(65)
        self.assertEqual({r["state"] for r in await self.records()}, {"accepted"})
        self.assertEqual([a[0] for a in self.fake.actions], ["add", "start"])

    async def test_interrupted_switch_cannot_be_replayed(self):
        await self.follow()
        with self.store.transaction(True) as db:
            db.execute(
                "UPDATE operations SET phase='switching' WHERE hash=?", (self.old,)
            )
        from cola2.delivery import recover

        recover(self.store, None, self.hub)
        await self.check(70)
        self.assertEqual(
            {r["phase"] for r in await self.records() if r["episode"] > 1}, {"held"}
        )
        self.assertNotIn(self.new, self.fake.tasks)
