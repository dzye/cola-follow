"""Offline replay of ten sanitized observations. Only synthetic files are transferred."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import test_packs as packs
import test_sources as fx

from cola2 import delivery
from cola2 import subscriptions as su
from cola2.common import now, station_key
from cola2.connectors import Hub
from cola2.db import Database
from cola2.legacy.clients import Cola
from cola2.legacy.metainfo import torrent_digest


class Lab(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fx.Migration.asyncSetUp
    admin = fx.Migration.admin

    async def test_seven(self):
        snapshot = json.loads(Path(__file__).with_name("cola_replay.json").read_text())
        data = snapshot["data"]
        terms = {x["id"]: x for x in snapshot["terms"]}
        mapping = {r["media_id"]: r["category"] + ":w" + str(r["id"]) for r in data}
        mapping["rc152014"] = mapping["rc151745"]
        hub = Hub(
            sites={
                "cola": dict(
                    domain="www.colapt.com",
                    adapter="colapt",
                    token="offline_fixture",
                    media=mapping,
                )
            },
            downloader=dict(
                allow_add=True,
                qb_url="http://127.0.0.1:1",
                qb_user="",
                qb_pass="",
                instance="fake",
                directory="/isolated",
            ),
        )
        fake = hub.qb = packs.Downloader()
        store = Database(self.root)
        clock = patch("cola2.legacy.cola_terms.datetime", wraps=datetime).start()
        self.addCleanup(patch.stopall)
        clock.now.side_effect = lambda tz: datetime(2026, 12, 31, 2, 38, tzinfo=tz)
        with (
            patch("socket.create_connection", side_effect=AssertionError("network")),
            patch.object(Cola, "page") as page,
            patch.object(Cola, "detail") as detail,
            patch.object(Cola, "torrent") as torrent,
        ):
            async with fx.base.service(self.root, hub=hub) as c:
                await self.admin(c)
                res = await c.post(
                    "admin/sites",
                    json=dict(
                        id="cola",
                        domain="www.colapt.com",
                        label="COLAPT",
                        adapter="colapt",
                        kind="tv",
                        priority=1,
                        enabled=True,
                        follow=True,
                        members=True,
                        packs="partial",
                    ),
                )
                assert res.status_code == 201, res.text
                await fx.Migration.member(self, c)
                output = []
                for r in data:
                    sid = str(r["id"])
                    eps = r["held"]
                    last = max(eps)
                    season = r["season"]
                    work = mapping[r["media_id"]]
                    policy = dict(
                        colaPacks="partial",
                        restored=True,
                        automatic=True,
                        generation=sid,
                        version=hub.version,
                        sources={"cola": 1},
                        site="cola",
                        folder="",
                        switch=False,
                        spec=dict(
                            query=r["query"],
                            kind=r["category"],
                            season=season,
                            sites=["cola"],
                            year=str(r["year"]),
                        ),
                        quality=r["locked_resolution"],
                        preferredGroup=r["preferred_group"],
                    )
                    with store.transaction(True) as db:
                        uid = db.execute(
                            'select id from users where role="admin"'
                        ).fetchone()[0]
                        db.execute(
                            "insert into subscriptions(id,owner,work,season,start,created,title,policy,status,due) values(?,?,?,?,?,0,?,?,'active',0)",
                            (
                                sid,
                                uid,
                                work,
                                season,
                                r["start_ep"],
                                r["title"],
                                json.dumps(policy),
                            ),
                        )
                        for n in eps:
                            if n == last:
                                continue
                            oid = f"{sid}-{n}"
                            db.execute(
                                "insert into operations(id,client,hash,file_index,state) values(?,'history',?,0,'accepted')",
                                (oid, oid),
                            )
                            db.execute(
                                "insert into records(id,owner,operation,kind,work,season,episode,created,request_key,payload) values(?,?,?,'check',?,?,?,0,?,'{}')",
                                (oid, uid, oid, work, season, n, oid),
                            )
                    pages = r["pages"]
                    details = {}
                    raw = {}
                    for pg in pages:
                        for it in pg:
                            for v in it["versions"]:
                                rid = v["id"]
                                v.update(v["price"], release_group=v["group"])
                                if rid not in terms:
                                    continue
                                v["promotion"] = terms[rid]["promo"]
                                files = [
                                    dict(
                                        name=f"Test{sid}.S{season:02d}E{n:02d}.mkv",
                                        size=12,
                                    )
                                    for n in v["eps"]
                                ]
                                info = (
                                    {b"name": files[0]["name"].encode(), b"length": 12}
                                    if len(files) == 1
                                    else {
                                        b"name": b"Test",
                                        b"files": [
                                            {
                                                b"path": [f["name"].encode()],
                                                b"length": 12,
                                            }
                                            for f in files
                                        ],
                                    }
                                )
                                raw[rid] = fx.encode(
                                    {
                                        b"announce": b"https://www.colapt.com/announce",
                                        b"info": {
                                            **info,
                                            b"piece length": 16384,
                                            b"pieces": b"x" * 20,
                                            b"private": 1,
                                        },
                                    }
                                )
                                h = torrent_digest(raw[rid])
                                fake.media[h] = "cola", files
                                v.update(info_hash=h, size_bytes=12 * len(files))
                                details[rid] = dict(
                                    id=rid,
                                    media_id=terms[rid]["media"],
                                    download_allowed=True,
                                    seed_guard=terms[rid]["guard"],
                                    promotion=v["promotion"],
                                    info_hash=h,
                                )
                    page.side_effect = lambda params, n, size: dict(
                        items=pages[n - 1], total_pages=len(pages)
                    )
                    detail.side_effect = details.__getitem__
                    torrent.side_effect = raw.__getitem__
                    start = len(fake.tasks)
                    before = torrent.call_count
                    checks = []
                    for attempt in range(2):
                        with store.transaction(True) as db:
                            db.execute(
                                "update subscriptions set due=0 where id=?", (sid,)
                            )
                        su.tick(store, hub, None)
                        with store.transaction() as db:
                            checks.append(
                                db.execute(
                                    "select summary from subscriptions where id=?",
                                    (sid,),
                                ).fetchone()[0]
                            )
                            ops = db.execute(
                                "select state,proof from operations where client!='history' and json_extract(proof,'$.sub')=?",
                                (sid,),
                            ).fetchall()

                    self.assertTrue(ops, checks)
                    proof = json.loads(ops[0]["proof"])
                    from cola2.legacy.clients import standard_video_name

                    names = (
                        [f["dest"] for f in proof["layout"] if f["episode"] == last]
                        if proof["layout"]
                        else [proof["file"]]
                    )
                    self.assertEqual(
                        names, [standard_video_name(r["title"], season, last, ".mkv")]
                    )
                    assert (
                        proof["selected"] == [last]
                        and len(ops) == 1
                        and len(fake.tasks) - start == 1
                        and torrent.call_count - before == 1
                        and ops[0]["state"] == "accepted"
                    )
                    with store.transaction(True) as db:
                        db.execute(
                            """insert into subscriptions(id,owner,work,season,start,created,title,policy,status,due) select 'other'||id,(select id from users where role!='admin'),work,season,?,0,title,policy,status,0 from subscriptions where id=?""",
                            (last, sid),
                        )
                    su.tick(store, hub, None)
                    with store.transaction() as db:
                        other = db.execute(
                            "select summary from subscriptions where id=?",
                            ("other" + sid,),
                        ).fetchone()[0]
                        assert (
                            "关联 1 集" in other
                            and len(fake.tasks) - start == 1
                            and torrent.call_count - before == 1
                        ), other
                        assert db.execute(
                            "select count(distinct owner), count(distinct operation) from records where work=? and episode=?",
                            (work, last),
                        ).fetchone()[:] == (2, 1)
                    output.append(proof["rid"])
                    if sid == "10":
                        self.assertIn("106、107", checks[0])
                        self.assertIn("106、107", checks[-1])
                self.assertEqual(
                    output,
                    ["62754", "60610", "61236", "63469", "61772", "59865", "51969"],
                )
                # Both owners share a receipt only for the original downloader task.
                with store.transaction(True) as db:
                    op = db.execute(
                        "select * from operations where id in (select operation from records group by operation having count(distinct owner)=2) limit 1"
                    ).fetchone()
                    proof = json.loads(op["proof"])
                    key = proof["stationKey"]
                    self.assertTrue(key)
                    db.execute(
                        "UPDATE seed_sync SET report=?",
                        (
                            json.dumps(
                                {"receipts": {key: {"at": now(), "active": True}}}
                            ),
                        ),
                    )

                    def states():
                        out = []
                        for u in db.execute(
                            "select distinct owner from records where operation=?",
                            (op["id"],),
                        ):
                            item = delivery.present(
                                db.execute(
                                    delivery.READ + " AND r.operation=?",
                                    (u[0], op["id"]),
                                ).fetchone()
                            )
                            self.assertNotIn("receipt", item)
                            out.append(item["stationStatus"])
                        return out

                    self.assertEqual(states(), ["confirmed", "confirmed"])
                    proof["added"] += 1
                    proof["stationKey"] = station_key(
                        hub.instance,
                        op["hash"],
                        proof["added"],
                        proof["site"],
                        proof["rid"],
                    )
                    db.execute(
                        "update operations set proof=? where id=?",
                        (json.dumps(proof), op["id"]),
                    )
                    self.assertEqual(states(), ["unknown", "unknown"])
